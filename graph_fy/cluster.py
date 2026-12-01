"""Community detection on NetworkX graphs. Uses Leiden (graspologic) if available, falls back to Louvain (networkx). Splits oversized communities. Returns cohesion scores."""
from __future__ import annotations
import collections.abc
import contextlib
import hashlib
import inspect
import io
import json
import os
import sys
from collections import Counter
from pathlib import Path
import networkx as nx


# Sidecar that caches the last computed community assignment next to graph.json,
# keyed by a hash of the graph topology that produced it (see _topology_hash).
_PARTITION_CACHE_NAME = ".graph_fy_partition_cache.json"


def _topology_hash(
    G: nx.Graph,
    *,
    resolution: float,
    exclude_hubs_percentile: float | None,
    ambiguous_scale: float = 1.0,
) -> str:
    """Cheap, order-independent fingerprint of everything that affects the
    partition: the node set, the weighted + confidence-tagged edge set, and the
    clustering parameters.
    """
    acc_nodes = 0
    for n in G.nodes():
        d = hashlib.sha256(b"n\x00" + str(n).encode("utf-8", "replace")).digest()
        acc_nodes ^= int.from_bytes(d, "big")
    acc_edges = 0
    for u, v, attrs in G.edges(data=True):
        a, b = sorted((str(u), str(v)))
        w = repr(float(attrs.get("weight", 1.0)))
        c = str(attrs.get("confidence", ""))
        payload = ("e\x00" + a + "\x01" + b + "\x01" + w + "\x01" + c).encode(
            "utf-8", "replace"
        )
        acc_edges ^= int.from_bytes(hashlib.sha256(payload).digest(), "big")
    h = hashlib.sha256()
    h.update(
        repr(
            (
                "topology-v1",
                float(resolution),
                None if exclude_hubs_percentile is None else float(exclude_hubs_percentile),
                float(ambiguous_scale),
                bool(G.is_directed()),
                G.number_of_nodes(),
                G.number_of_edges(),
            )
        ).encode("utf-8")
    )
    h.update(acc_nodes.to_bytes(32, "big"))
    h.update(acc_edges.to_bytes(32, "big"))
    return "v1:" + h.hexdigest()


def _load_cached_partition(
    cache_path: "str | Path", topo_hash: str
) -> dict[int, list[str]] | None:
    """Return the cached community assignment iff it was computed for exactly this
    topology hash, else None. Any read/parse problem returns None (fail open)."""
    try:
        raw = json.loads(Path(cache_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("topology_hash") != topo_hash:
        return None
    comms = raw.get("communities")
    if not isinstance(comms, dict):
        return None
    try:
        return {int(cid): list(nodes) for cid, nodes in comms.items()}
    except (TypeError, ValueError):
        return None


def _store_cached_partition(
    cache_path: "str | Path", topo_hash: str, communities: dict[int, list[str]]
) -> None:
    """Persist ``communities`` keyed by ``topo_hash`` beside the graph, atomically."""
    from graph_fy.paths import write_json_atomic

    write_json_atomic(
        cache_path,
        {
            "version": 1,
            "topology_hash": topo_hash,
            "communities": {str(cid): nodes for cid, nodes in communities.items()},
        },
        ensure_ascii=False,
    )


def _suppress_output():
    """Context manager to suppress stdout/stderr during library calls.

    graspologic's leiden() emits ANSI escape sequences (progress bars,
    colored warnings) that corrupt PowerShell 5.1's scroll buffer on
    Windows (see issue #19). Redirecting stdout/stderr to devnull during
    the call prevents this without losing any graph_fy output.
    """
    return contextlib.redirect_stdout(io.StringIO())


def _sorted_native_edges(
    G: nx.Graph,
) -> list[tuple[str, str, float]] | None:
    edges: list[tuple[str, str, float]] = []
    for u, v, attrs in G.edges(data=True):
        if type(attrs) is not dict:
            return None
        weight = attrs.get("weight", 1.0)
        if type(weight) not in (float, int, str, bool):
            return None
        if (
            "self" in attrs
            or "u_of_edge" in attrs
            or "v_of_edge" in attrs
            or any(type(key) is not str for key in attrs)
        ):
            return None
        if v < u:
            u, v = v, u
        edges.append((u, v, float(weight)))
    edges.sort()
    return edges


def _native_leiden(
    G: nx.Graph,
    resolution: float,
    *,
    stable_graph: collections.abc.Callable[[], nx.Graph] | None = None,
) -> dict[str, int] | None:
    """Call graspologic_native.leiden() directly, bypassing graspologic's own
    package import.
    """
    try:
        import graspologic_native as gn
    except ImportError:
        return None

    edges = None
    if (
        stable_graph is not None
        and not G.is_directed()
        and not G.is_multigraph()
        and all(type(node) is str for node in G)
    ):
        try:
            edges = _sorted_native_edges(G)
        except (ValueError, OverflowError):
            pass
    id_to_node: dict[str, object] = {}
    if edges is not None:
        nodes = sorted(G)
        id_to_node = {node: node for node in nodes}
    else:
        if stable_graph is not None:
            G = stable_graph()
        if G.is_directed() or G.is_multigraph():
            return None

        nodes = G.nodes()
        for node in nodes:
            key = str(node)
            existing = id_to_node.get(key)
            if existing is not None and existing != node:
                return None  # let graspologic.partition.leiden's own check handle/raise on this
            id_to_node[key] = node

        edges = [
            (str(u), str(v), float(attrs.get("weight", 1.0)))
            for u, v, attrs in G.edges(data=True)
        ]

    try:
        old_stderr = sys.stderr
        try:
            sys.stderr = io.StringIO()
            with _suppress_output():
                _quality, native_partitions = gn.leiden(
                    edges=edges,
                    starting_communities=None,
                    resolution=resolution,
                    randomness=0.001,
                    iterations=1,
                    use_modularity=True,
                    seed=42,
                    trials=1,
                )
        finally:
            sys.stderr = old_stderr
    except Exception:
        return None

    partition = {
        id_to_node[node_id]: community
        for node_id, community in native_partitions.items()
    }
    next_community = max(partition.values(), default=-1) + 1
    for node in nodes:
        if node not in partition:
            partition[node] = next_community
            next_community += 1
    return partition


def _stable_partition_graph(G: nx.Graph) -> nx.Graph:
    stable = nx.Graph()
    stable.add_nodes_from(sorted(G.nodes(), key=str))
    edge_rows = sorted(
        G.edges(data=True),
        key=lambda row: (
            *sorted((str(row[0]), str(row[1]))),
            float(row[2].get("weight", 1.0)),
        ),
    )
    for src, tgt, attrs in edge_rows:
        stable.add_edge(src, tgt, **attrs)
    return stable


def _partition(G: nx.Graph, resolution: float = 1.0) -> dict[str, int]:
    """Run community detection. Returns {node_id: community_id}."""
    stable = None

    def get_stable_graph() -> nx.Graph:
        nonlocal stable
        if stable is None:
            stable = _stable_partition_graph(G)
        return stable

    native_result = _native_leiden(G, resolution, stable_graph=get_stable_graph)
    if native_result is not None:
        return native_result

    stable = get_stable_graph()

    try:
        from graspologic.partition import leiden
        lsig = inspect.signature(leiden).parameters
        kwargs: dict = {}
        if "random_seed" in lsig:
            kwargs["random_seed"] = 42
        if "trials" in lsig:
            kwargs["trials"] = 1
        if "resolution" in lsig:
            kwargs["resolution"] = resolution
        # Suppress graspologic output to prevent ANSI escape codes from
        # corrupting PowerShell 5.1 scroll buffer (issue #19)
        old_stderr = sys.stderr
        try:
            sys.stderr = io.StringIO()
            with _suppress_output():
                result = leiden(stable, **kwargs)
        finally:
            sys.stderr = old_stderr
        return result
    except ImportError:
        pass

    # Fallback: networkx louvain (available since networkx 2.7).
    # Inspect kwargs to stay compatible across NetworkX versions — max_level
    # was added in a later release and prevents hangs on large sparse graphs.
    kwargs: dict = {"seed": 42, "threshold": 1e-4, "resolution": resolution}
    if "max_level" in inspect.signature(nx.community.louvain_communities).parameters:
        kwargs["max_level"] = 10
    communities = nx.community.louvain_communities(stable, **kwargs)
    return {node: cid for cid, nodes in enumerate(communities) for node in nodes}


_MAX_COMMUNITY_FRACTION = 0.25   # communities larger than 25% of graph get split
_MIN_SPLIT_SIZE = 10             # only split if community has at least this many nodes
_COHESION_SPLIT_THRESHOLD = 0.05 # re-split communities with cohesion below this
_COHESION_SPLIT_MIN_SIZE = 50    # only cohesion-split if community has at least this many nodes


def label_communities_by_hub(
    G: nx.Graph, communities: dict[int, list[str]]
) -> dict[int, str]:
    """Deterministic, LLM-free community labels: name each community after its
    highest-degree member — the structural hub — so a report reads ``auth`` /
    ``log_action`` instead of ``Community 70``. Degree is measured on the full graph
    ``G``; ties break by node id for run-to-run stability. A community whose members
    are all absent from ``G`` falls back to ``Community {cid}``.

    Used as the default (no-backend) labeler; an LLM naming pass, when configured,
    overrides these with richer names.
    """
    labels: dict[int, str] = {}
    for cid, members in communities.items():
        present = [n for n in members if n in G]
        if not present:
            labels[cid] = f"Community {cid}"
            continue
        # highest degree wins; ties broken by node id (ascending) for determinism
        hub = min(present, key=lambda n: (-G.degree(n), str(n)))
        name = str(G.nodes[hub].get("label") or hub).strip()
        if name.endswith("()"):
            name = name[:-2]
        labels[cid] = name or f"Community {cid}"
    return labels


def community_member_sigs(communities: dict[int, list[str]]) -> dict[int, str]:
    """Per-community membership fingerprints: ``{cid: sha256(sorted member ids)}``.

    Persisted next to ``.graph_fy_labels.json`` so a later ``cluster-only`` can tell
    which communities actually changed since labeling. A cid whose members no longer
    hash the same is a different community — reusing its old (LLM) label there is the
    "stale label after re-scoping" bug this guards against. Deterministic; independent
    of cid index, node order, and machine.
    """
    import hashlib

    sigs: dict[int, str] = {}
    for cid, members in communities.items():
        h = hashlib.sha256()
        for nid in sorted(str(n) for n in members):
            h.update(nid.encode("utf-8", "replace"))
            h.update(b"\x00")
        sigs[cid] = h.hexdigest()[:16]
    return sigs


def cluster(
    G: nx.Graph,
    resolution: float = 1.0,
    exclude_hubs_percentile: float | None = None,
    cache_dir: "str | Path | None" = None,
) -> dict[int, list[str]]:
    """Run Leiden community detection. Returns {community_id: [node_ids]}.

    Community IDs are stable across runs: 0 = largest community after splitting.
    Oversized communities (> 25% of graph nodes, min 10) are split by running
    a second Leiden pass on the subgraph.

    Accepts directed or undirected graphs. DiGraphs are converted to undirected
    internally since Louvain/Leiden require undirected input.

    resolution: passed to Leiden/Louvain. >1.0 = more smaller communities,
        <1.0 = fewer larger communities. Default 1.0.
    exclude_hubs_percentile: if set (0-100), nodes whose degree exceeds this
        percentile are excluded from partitioning and reattached to their
        majority-vote neighbour community afterwards. Useful for staging/utility
        super-hubs that inflate god-node rankings (#919).
    cache_dir: optional directory where the computed partition is persisted
        keyed by a hash of the graph topology.
    """
    if G.number_of_nodes() == 0:
        return {}
    if G.is_directed():
        G = G.to_undirected()
    if G.number_of_edges() == 0:
        return {i: [n] for i, n in enumerate(sorted(G.nodes))}

    _cache_path = None
    _topo_hash = None
    if cache_dir is not None:
        try:
            _cache_path = Path(cache_dir) / _PARTITION_CACHE_NAME
            _topo_hash = _topology_hash(
                G,
                resolution=resolution,
                exclude_hubs_percentile=exclude_hubs_percentile,
            )
            _cached = _load_cached_partition(_cache_path, _topo_hash)
            if _cached is not None:
                return _cached
        except Exception:
            _cache_path = None

    # Compute hub exclusion set before removing anything so degree is based on full graph
    hub_nodes: set[str] = set()
    if exclude_hubs_percentile is not None:
        degrees = sorted(d for _, d in G.degree())
        if degrees:
            idx = max(0, int(len(degrees) * exclude_hubs_percentile / 100) - 1)
            threshold = degrees[idx]
            hub_nodes = {n for n, d in G.degree() if d > threshold}

    # Leiden warns and drops isolates - handle them separately
    # Also exclude hub nodes from partitioning so they don't pull unrelated
    # subsystems into the same community
    excluded = hub_nodes
    isolates = [n for n in G.nodes() if G.degree(n) == 0 and n not in excluded]
    connected_nodes = [n for n in G.nodes() if G.degree(n) > 0 and n not in excluded]
    connected = G.subgraph(connected_nodes)

    raw: dict[int, list[str]] = {}
    if connected.number_of_nodes() > 0:
        partition = _partition(connected, resolution=resolution)
        for node, cid in partition.items():
            raw.setdefault(cid, []).append(node)

    # Each isolate becomes its own single-node community
    next_cid = max(raw.keys(), default=-1) + 1
    for node in isolates:
        raw[next_cid] = [node]
        next_cid += 1

    # Reattach excluded hubs by majority-vote neighbour community
    if hub_nodes:
        node_community: dict[str, int] = {n: cid for cid, nodes in raw.items() for n in nodes}
        for hub in sorted(hub_nodes):
            votes: dict[int, int] = {}
            for nb in G.neighbors(hub):
                cid = node_community.get(nb)
                if cid is not None:
                    votes[cid] = votes.get(cid, 0) + 1
            if votes:
                best = min(votes, key=lambda c: (-votes[c], c))
                raw.setdefault(best, []).append(hub)
                node_community[hub] = best
            else:
                raw[next_cid] = [hub]
                node_community[hub] = next_cid
                next_cid += 1

    # Split oversized communities
    max_size = max(_MIN_SPLIT_SIZE, int(G.number_of_nodes() * _MAX_COMMUNITY_FRACTION))
    final_communities: list[list[str]] = []
    for nodes in raw.values():
        if len(nodes) > max_size:
            final_communities.extend(_split_community(G, nodes))
        else:
            final_communities.append(nodes)

    # Second pass: re-split low-cohesion communities caused by doc-hub nodes
    # that bridge otherwise-unrelated subsystems (e.g. CLAUDE.md connected to everything).
    second_pass: list[list[str]] = []
    for nodes in final_communities:
        if len(nodes) >= _COHESION_SPLIT_MIN_SIZE and cohesion_score(G, nodes) < _COHESION_SPLIT_THRESHOLD:
            splits = _split_community(G, nodes)
            second_pass.extend(splits if len(splits) > 1 else [nodes])
        else:
            second_pass.append(nodes)
    final_communities = second_pass

    # Re-index by size descending. The tuple(sorted(nodes)) tiebreak makes this a
    # TOTAL order, so an identical grouping always gets identical community IDs.
    # Without it, the hundreds of equal-sized small communities are ordered by the
    # partitioner's (not seed-stable) enumeration order, so their integer IDs
    # permute run-to-run - which reads as massive "community churn" in a per-node
    # cid diff even though the actual grouping is reproducible (#1090 follow-up).
    final_communities.sort(key=lambda nodes: (-len(nodes), tuple(sorted(map(str, nodes)))))
    result = {i: sorted(nodes) for i, nodes in enumerate(final_communities)}
    if _cache_path is not None and _topo_hash is not None:
        try:
            _store_cached_partition(_cache_path, _topo_hash, result)
        except Exception:
            pass
    return result


def _split_community(G: nx.Graph, nodes: list[str]) -> list[list[str]]:
    """Run a second Leiden pass on a community subgraph to split it further."""
    subgraph = G.subgraph(nodes)
    if subgraph.number_of_edges() == 0:
        # No edges - split into individual nodes
        return [[n] for n in sorted(nodes)]
    try:
        sub_partition = _partition(subgraph)
        sub_communities: dict[int, list[str]] = {}
        for node, cid in sub_partition.items():
            sub_communities.setdefault(cid, []).append(node)
        if len(sub_communities) <= 1:
            return [sorted(nodes)]
        return [sorted(v) for v in sub_communities.values()]
    except Exception:
        return [sorted(nodes)]


def cohesion_score(G: nx.Graph, community_nodes: list[str]) -> float:
    """Ratio of actual intra-community edges to maximum possible."""
    n = len(community_nodes)
    if n <= 1:
        return 1.0
    node_set = set(community_nodes)
    adj = G.adj
    # Exclude self-loops (#3558) and avoid allocating a SubGraphView (#5549).
    # On a MultiGraph or DiGraph, multiple edges joining the same pair must not
    # inflate the numerator beyond 1 connection per pair (#5459).
    if G.is_multigraph() or G.is_directed():
        pairs: set[tuple[str, str]] = set()
        for u in node_set:
            if u not in adj:
                continue
            su = str(u)
            for v in adj[u]:
                if v in node_set and v != u:
                    sv = str(v)
                    pairs.add((su, sv) if su <= sv else (sv, su))
        actual = len(pairs)
    else:
        edge_endpoints = 0
        for u in node_set:
            if u in adj:
                for v in adj[u]:
                    if v in node_set and v != u:
                        edge_endpoints += 1
        actual = edge_endpoints // 2
    possible = n * (n - 1) / 2
    return min(1.0, actual / possible) if possible > 0 else 0.0


def score_all(G: nx.Graph, communities: dict[int, list[str]]) -> dict[int, float]:
    """Compute cohesion_score for all communities in a single O(|E|) pass (#5510)."""
    if not communities:
        return {}
    node_comm: dict[str, int] = {}
    for cid, nodes in communities.items():
        if len(nodes) <= 1:
            continue
        for node in nodes:
            if node in node_comm:
                return {c: cohesion_score(G, ns) for c, ns in communities.items()}
            node_comm[node] = cid

    if G.is_multigraph() or G.is_directed():
        seen_pairs: dict[int, set[tuple[str, str]]] = {
            cid: set() for cid, nodes in communities.items() if len(nodes) > 1
        }
        for u, v in G.edges():
            if u == v:
                continue
            cu = node_comm.get(u)
            if cu is not None and cu == node_comm.get(v):
                su, sv = str(u), str(v)
                seen_pairs[cu].add((su, sv) if su <= sv else (sv, su))
        counts = {cid: len(pairs) for cid, pairs in seen_pairs.items()}
    else:
        counts = {cid: 0 for cid, nodes in communities.items() if len(nodes) > 1}
        for u, v in G.edges():
            if u == v:
                continue
            cu = node_comm.get(u)
            if cu is not None and cu == node_comm.get(v):
                counts[cu] += 1

    result: dict[int, float] = {}
    for cid, nodes in communities.items():
        n = len(nodes)
        if n <= 1:
            result[cid] = 1.0
        else:
            possible = n * (n - 1) / 2
            result[cid] = min(1.0, counts[cid] / possible) if possible > 0 else 0.0
    return result


def remap_communities_to_previous(
    communities: dict[int, list[str]],
    previous_node_community: dict[str, int],
) -> dict[int, list[str]]:
    """Remap community IDs to maximize overlap with a previous assignment.

    Uses greedy one-to-one matching by intersection size, then assigns fresh IDs
    to unmatched communities in deterministic order (size desc, lexical tie-break).
    """
    if not communities:
        return {}

    overlaps: list[tuple[int, int, int]] = []
    for new_cid, nodes in communities.items():
        counts = Counter(
            previous_node_community[node]
            for node in set(nodes)
            if node in previous_node_community
        )
        overlaps.extend((count, old_cid, new_cid) for old_cid, count in counts.items())
    overlaps.sort(key=lambda x: (-x[0], x[1], x[2]))

    new_to_final: dict[int, int] = {}
    used_old_ids: set[int] = set()
    matched_new_ids: set[int] = set()
    for _overlap, old_cid, new_cid in overlaps:
        if old_cid in used_old_ids or new_cid in matched_new_ids:
            continue
        new_to_final[new_cid] = old_cid
        used_old_ids.add(old_cid)
        matched_new_ids.add(new_cid)

    unmatched = [cid for cid in communities if cid not in matched_new_ids]
    unmatched.sort(key=lambda cid: (-len(communities[cid]), tuple(sorted(communities[cid]))))
    next_id = 0
    for new_cid in unmatched:
        while next_id in used_old_ids:
            next_id += 1
        new_to_final[new_cid] = next_id
        used_old_ids.add(next_id)
        next_id += 1

    remapped: dict[int, list[str]] = {}
    for new_cid, nodes in communities.items():
        remapped[new_to_final[new_cid]] = sorted(nodes)
    return dict(sorted(remapped.items(), key=lambda kv: kv[0]))
