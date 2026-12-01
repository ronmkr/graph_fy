"""Graph traversal, contextual filtering, subgraph formatting, and node resolution for graph_fy serve."""
from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
from pathlib import Path
from typing import NamedTuple

import networkx as nx

from graph_fy.build import _CONFIDENCE_RANK, edge_data, edge_datas, edge_evidence
from graph_fy.export import _strip_diacritics
from graph_fy.security import sanitize_label, _CONTROL_CHAR_RE
from graph_fy.serve_search import (
    _search_tokens,
    _query_terms,
    _score_nodes,
    _score_query,
    _pick_scored_endpoint,
    _pick_seeds,
    _trigram_candidates,
    _RELATIONAL_INTENT_TERMS,
)


def _get_serve_attr(name: str, default=None):
    mod = sys.modules.get("graph_fy.serve")
    if mod is not None and hasattr(mod, name):
        val = getattr(mod, name)
        current_func = globals().get(name)
        if val is not current_func:
            return val
    return default

_CONTEXT_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("call", ("call", "calls", "called", "caller", "callers", "invoke", "invokes", "invoked")),
    ("import", ("import", "imports", "imported", "module", "modules")),
    ("field", ("field", "fields", "member", "members", "property", "properties")),
    ("parameter_type", ("parameter", "parameters", "param", "params", "argument", "arguments")),
    ("return_type", ("return", "returns", "returned")),
    ("generic_arg", ("generic", "generics", "template", "templates")),
)


_CONTEXT_FILTER_ALIASES: dict[str, str] = {
    "param": "parameter_type",
    "params": "parameter_type",
    "parameter": "parameter_type",
    "parameters": "parameter_type",
    "argument": "parameter_type",
    "arguments": "parameter_type",
    "arg": "parameter_type",
    "args": "parameter_type",
    "return": "return_type",
    "returns": "return_type",
    "returned": "return_type",
    "generic": "generic_arg",
    "generics": "generic_arg",
    "template": "generic_arg",
    "templates": "generic_arg",
    "annotation": "attribute",
    "annotations": "attribute",
    "decorator": "attribute",
    "decorators": "attribute",
    "calls": "call",
    "called": "call",
    "invoke": "call",
    "invocation": "call",
    "fields": "field",
    "property": "field",
    "properties": "field",
    "member": "field",
    "members": "field",
    "imports": "import",
    "imported": "import",
    "module": "import",
    "modules": "import",
    "exports": "export",
    "exported": "export",
}


def _normalize_context_filters(filters: list[str] | None) -> list[str]:
    if not filters:
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for value in filters:
        key = _strip_diacritics(str(value)).strip().lower()
        if not key:
            continue
        key = _CONTEXT_FILTER_ALIASES.get(key, key)
        if key not in seen:
            seen.add(key)
            normalized.append(key)
    return normalized


def _infer_context_filters(question: str) -> list[str]:
    lowered = {
        _strip_diacritics(token).lower()
        for token in question.replace("?", " ").replace(",", " ").split()
    }
    inferred: list[str] = []
    for context, hints in _CONTEXT_HINTS:
        if any(hint in lowered for hint in hints):
            inferred.append(context)
    return inferred


def _resolve_context_filters(question: str, explicit_filters: list[str] | None = None) -> tuple[list[str], str | None]:
    normalized = _normalize_context_filters(explicit_filters)
    if normalized:
        return normalized, "explicit"
    inferred = _infer_context_filters(question)
    if inferred:
        return inferred, "heuristic"
    return [], None


def _filter_graph_by_context(G: nx.Graph, context_filters: list[str] | None) -> nx.Graph:
    filters = set(_normalize_context_filters(context_filters))
    if not filters:
        return G
    H = G.__class__()
    H.add_nodes_from(G.nodes(data=True))
    if isinstance(G, (nx.MultiGraph, nx.MultiDiGraph)):
        for u, v, key, data in G.edges(keys=True, data=True):
            if data.get("context") in filters:
                H.add_edge(u, v, key=key, **data)
    else:
        for u, v, data in G.edges(data=True):
            if data.get("context") in filters:
                H.add_edge(u, v, **data)
    return H


def _complete_induced_edges(G: nx.Graph, visited: set[str], edges_seen: list[tuple]) -> None:
    """Append edges between visited nodes that the traversal never recorded (#2323).

    Both traversals only record an edge that *discovers* an unvisited neighbour,
    so what they return is a traversal tree, not the induced subgraph over the
    nodes they return. `_bfs` marks every seed visited up front, so an edge
    between two seeds can never be recorded — the reported symptom, where both
    endpoints render and the edge between them does not. It drops ordinary
    cross-edges for the same reason. `_dfs` appends on push rather than on
    visit, so it already captured those; its one gap is an edge between two
    non-seed hubs, since neither endpoint is ever expanded.

    Scans only edges incident to `visited`, so cost tracks the subgraph rather
    than the whole graph, bounded by O(2E) overall. A visited hub is rescanned
    in full even though the traversal deliberately did not expand it — that is
    unavoidable, since a hub-to-hub edge is exactly the case `_dfs` misses.
    `G` here is the context-filtered `traversal_graph` (see
    `_query_graph_text`), so a filtered-out relation cannot reappear.

    Self-loops are skipped. A recursive function legitimately carries one, but
    neither traversal has ever recorded one (`n` is always already visited when
    its own self-loop is examined), and surfacing them is a separate output
    change from the missing edges reported here.

    Dedup keys on the ordered pair for directed graphs and the unordered pair
    otherwise: on a DiGraph `u->v` and `v->u` are genuinely distinct edges
    (mutual recursion, circular imports), and collapsing them would drop a real
    one. On a multigraph parallel edges collapse to one entry, matching the
    renderer, which already shows only the first (`_subgraph_to_text`).

    Traversal edges keep their discovery order; completions are appended after.
    """
    directed = G.is_directed()

    def _key(u: str, v: str):
        return (u, v) if directed else frozenset((u, v))

    seen = {_key(u, v) for u, v in edges_seen}
    # sorted() so the appended order can't shift run-to-run with CPython's
    # per-process string-hash seed, the same reason the renderer sorts (#1753).
    for u, v in G.edges(sorted(visited)):
        if u == v or v not in visited:
            continue
        key = _key(u, v)
        if key in seen:
            continue
        seen.add(key)
        edges_seen.append((u, v))


def _bfs(G: nx.Graph, start_nodes: list[str], depth: int) -> tuple[set[str], list[tuple]]:
    # Compute hub threshold: nodes above this degree are not expanded as transit.
    # p99 of degree distribution, floored at 50 to avoid over-blocking small graphs.
    degrees = [G.degree(n) for n in G.nodes()]
    if degrees:
        degrees_sorted = sorted(degrees)
        p99_idx = int(len(degrees_sorted) * 0.99)
        hub_threshold = max(50, degrees_sorted[p99_idx])
    else:
        hub_threshold = 50
    seed_set = set(start_nodes)
    visited: set[str] = set(start_nodes)
    frontier = set(start_nodes)
    edges_seen: list[tuple] = []
    for _ in range(depth):
        next_frontier: set[str] = set()
        for n in frontier:
            # Don't expand through high-degree hubs (except seeds - a hub that
            # is the starting node should still be explored).
            if n not in seed_set and G.degree(n) >= hub_threshold:
                continue
            for neighbor in G.neighbors(n):
                if neighbor not in visited:
                    next_frontier.add(neighbor)
                    edges_seen.append((n, neighbor))
        visited.update(next_frontier)
        frontier = next_frontier
    _complete_induced_edges(G, visited, edges_seen)
    return visited, edges_seen


def _dfs(G: nx.Graph, start_nodes: list[str], depth: int) -> tuple[set[str], list[tuple]]:
    degrees = [G.degree(n) for n in G.nodes()]
    if degrees:
        degrees_sorted = sorted(degrees)
        p99_idx = int(len(degrees_sorted) * 0.99)
        hub_threshold = max(50, degrees_sorted[p99_idx])
    else:
        hub_threshold = 50
    seed_set = set(start_nodes)
    visited: set[str] = set()
    edges_seen: list[tuple] = []
    stack = [(n, 0) for n in reversed(start_nodes)]
    while stack:
        node, d = stack.pop()
        if node in visited or d > depth:
            continue
        visited.add(node)
        if node not in seed_set and G.degree(node) >= hub_threshold:
            continue
        for neighbor in G.neighbors(node):
            if neighbor not in visited:
                stack.append((neighbor, d + 1))
                edges_seen.append((node, neighbor))
    _complete_induced_edges(G, visited, edges_seen)
    return visited, edges_seen


def _subgraph_to_text(G: nx.Graph, nodes: set[str], edges: list[tuple], token_budget: int = 2000, *, seeds: list[str] | None = None) -> str:
    """Render subgraph text under token budget (~3 chars/token)."""
    char_budget = token_budget * 3
    lines = []
    # Optional work-memory overlay sidecar.
    overlay = getattr(G, "graph", {}).get("_learning_overlay", {}) or {}
    seed_set = set(seeds or [])
    seed_hits = [n for n in (seeds or []) if n in nodes]
    # Rank non-seeds by hop distance to prioritize close neighbors over hubs.
    def _adj(n):
        if G.is_directed():
            yield from G.successors(n)
            yield from G.predecessors(n)
        else:
            yield from G.neighbors(n)
    dist: dict[str, int] = {n: 0 for n in seed_hits}
    frontier, hop = seed_hits, 0
    while frontier:
        hop += 1
        nxt = []
        for n in frontier:
            for nb in _adj(n):
                if nb in nodes and nb not in dist:
                    dist[nb] = hop
                    nxt.append(nb)
        frontier = nxt
    ordered = seed_hits + sorted(
        nodes - seed_set,
        key=lambda n: (dist.get(n, 1 << 30), -G.degree(n), str(n)),
    )
    for nid in ordered:
        d = G.nodes[nid]
        # Sanitize metadata; count learning suffix in budget.
        entry = overlay.get(str(nid))
        learning_suffix = ""
        if entry:
            status = sanitize_label(str(entry.get("status", "")))
            if status:
                learning_suffix = f" learning={status}{':stale' if entry.get('stale') else ''}"
        attrs = d.get("attributes")
        attrs_suffix = ""
        if isinstance(attrs, dict) and attrs:
            pairs = []
            for k, v in sorted(attrs.items()):
                if isinstance(v, (dict, list)):
                    v_str = json.dumps(v, sort_keys=True)
                elif isinstance(v, str):
                    v_str = f'"{v}"'
                elif isinstance(v, bool):
                    v_str = "true" if v else "false"
                elif v is None:
                    v_str = "null"
                else:
                    v_str = str(v)
                if len(v_str) > 60:
                    v_str = v_str[:57] + "..."
                pairs.append(f"{k}={v_str}")
                if len(pairs) >= 10:
                    pairs.append("...")
                    break
            attrs_summary = ", ".join(pairs)
            if len(attrs_summary) > 200:
                attrs_summary = attrs_summary[:197] + "..."
            attrs_suffix = f" attrs={{{sanitize_label(attrs_summary)}}}"
        line = (
            f"NODE {sanitize_label(d.get('label', nid))} "
            f"[src={sanitize_label(str(d.get('source_file', '')))} "
            f"loc={sanitize_label(str(d.get('source_location', '')))} "
            f"community={sanitize_label(str(d.get('community_name') or d.get('community', '')))}"
            f"{learning_suffix}"
            f"{attrs_suffix}]"
        )
        lines.append(line)
    for u, v in edges:
        if u in nodes and v in nodes:
            raw = G[u][v]
            raw_edges = list(raw.values()) if isinstance(G, (nx.MultiGraph, nx.MultiDiGraph)) else [raw]
            for d in raw_edges:
                rels = d.get("relations") or [d.get("relation", "")]
                for rel in rels:
                    # Honor stored _src/_tgt direction over undirected BFS visit order.
                    src = d.get("_src", u)
                    tgt = d.get("_tgt", v)
                    # Guard against dangling endpoints in _src/_tgt.
                    if {src, tgt} != {u, v}:
                        src, tgt = u, v
                    context = d.get("context")
                    context_suffix = f" context={sanitize_label(str(context))}" if context else ""
                    # Use call site location rather than caller def line.
                    _loc = str(d.get("source_location") or "")
                    at_suffix = (
                        f" at={sanitize_label(str(d.get('source_file') or ''))}:{sanitize_label(_loc)}"
                        if _loc else ""
                    )
                    line = (
                        f"EDGE {sanitize_label(G.nodes[src].get('label', src))} "
                        f"--{sanitize_label(str(rel))} "
                        f"[{sanitize_label(str(d.get('confidence', '')))}{context_suffix}]--> "
                        f"{sanitize_label(G.nodes[tgt].get('label', tgt))}{at_suffix}"
                    )
                    lines.append(line)
    output = "\n".join(lines)
    if len(output) > char_budget:
        cut_at = output[:char_budget].rfind("\n")
        cut_at = cut_at if cut_at > 0 else char_budget
        # Preserve queried seed nodes regardless of budget cut.
        if seed_hits:
            seed_block_end = sum(len(lines[i]) + 1 for i in range(len(seed_hits))) - 1
            cut_at = max(cut_at, min(seed_block_end, len(output)))
        total_nodes = sum(1 for l in lines if l.startswith("NODE "))
        shown_nodes = output[:cut_at].count("\nNODE ") + (1 if output.startswith("NODE ") else 0)
        cut_count = total_nodes - shown_nodes
        # If all nodes fit and only edges overflow, return complete answer with notice.
        if cut_count == 0:
            total_edges = sum(1 for l in lines if l.startswith("EDGE "))
            est_tokens = len(output) // 3
            return (
                f"[i] Complete answer over budget: all {total_nodes} nodes and "
                f"{total_edges} edges shown (~{est_tokens} tokens vs the "
                f"requested ~{token_budget}-token budget). Edges are never "
                f"dropped once every node fits, so this is already the full "
                f"answer — raising --budget further will not shrink it. Narrow "
                f"with context_filter=['call'] or use get_node for a specific "
                f"symbol to reduce size instead.\n\n"
            ) + output
        # Prominent top notice for truncated node answers.
        output = (
            f"[!] TRUNCATED: showing {shown_nodes} of {total_nodes} nodes "
            f"(~{token_budget}-token budget). The answer may be among the "
            f"{cut_count} cut nodes — raise the token budget (CLI: --budget) or "
            f"narrow the query (e.g. context_filter=['call'], or get_node for a "
            f"specific symbol).\n\n"
            + output[:cut_at]
            + f"\n... (truncated — {cut_count} more nodes cut by ~{token_budget}-token budget."
            f" Narrow with context_filter=['call'] or use get_node for a specific symbol)"
        )
    return output


def _cut_lines_to_budget(lines: list[str], token_budget: int, narrow_hint: str) -> str:
    """Render pre-built lines under the same ~3-chars/token budget rule as
    _subgraph_to_text; over-budget output is cut at a line boundary with a count and a
    narrowing hint instead of flooding the caller's context window."""
    output = "\n".join(lines)
    char_budget = token_budget * 3
    if len(output) <= char_budget:
        return output
    cut_at = output[:char_budget].rfind("\n")
    cut_at = cut_at if cut_at > 0 else char_budget
    kept = output[:cut_at]
    shown = kept.count("\n") + 1
    cut_count = len(lines) - shown
    # Announce truncation at the TOP as well, matching _subgraph_to_text — a
    # bottom-only marker reads as silence/absence (the BUG-2 fix rationale). The
    # notice sits outside char_budget by design (one bounded wrapper line).
    return (
        f"[!] TRUNCATED: showing {shown} of {len(lines)} lines "
        f"(~{token_budget}-token budget). {narrow_hint}\n\n"
        + kept
        + f"\n... (truncated — {cut_count} more lines cut by ~{token_budget}-token budget. "
        + narrow_hint
        + ")"
    )


def _display_graph_path(graph_path: str) -> str:
    """Render a graph path for the query header.

    Relative to the CWD when it sits underneath it — `graph_fy_out/graph.json`,
    which is the ordinary case and stays short. Absolute otherwise, because a
    graph outside the directory you are standing in is precisely the situation
    the header exists to make visible (#2789). Always POSIX separators so the
    line reads the same on either platform. Falls back to the path as given if
    it cannot be resolved; this is a display helper and must never be the reason
    a query fails.
    """
    try:
        p = Path(graph_path).resolve()
        try:
            return p.relative_to(Path.cwd().resolve()).as_posix()
        except ValueError:
            return p.as_posix()
    except (OSError, RuntimeError, ValueError):
        return str(graph_path)


def _traversal_view(G: nx.Graph) -> nx.Graph:
    """Undirected copy of `G` for BFS/DFS, with true direction kept per edge.

    `_load_graph` forces `directed: True` so renderers can recover stored arc
    order (#2309), and on a DiGraph `G.neighbors()` yields successors only. The
    query traversals rely on `neighbors()`, so a seed with no outgoing edges — a
    leaf function that is only ever called, imported and contained — expanded
    to nothing: `query_graph` over MCP answered with the seed alone while the
    CLI `query`, which loads the same file undirected, returned the callers,
    the test and the neighbouring modules. Every other MCP tool was unaffected:
    `get_neighbors` walks successors and predecessors explicitly, and
    `shortest_path` builds its own graph from `_src`/`_tgt`.

    Mirrors the CLI loader: traverse undirected, stash `_src`/`_tgt` on each
    edge so `_subgraph_to_text` still renders caller->callee regardless of the
    side the traversal reached the edge from. Markers already present on an
    edge win, for the same reason as in the CLI (#2309). An undirected input is
    returned as-is, so the CLI path is unchanged.

    Mutual arcs `u->v` and `v->u` (mutual recursion, a circular import) fold
    into one undirected edge on a plain `DiGraph` input, the later one winning
    — the same fold the CLI loader performs when `json_graph.node_link_graph`
    reads the undirected on-disk graph into an `nx.Graph`, which is what keeps
    the two surfaces' output identical. The renderer shows one edge per pair
    in any case. On a `MultiDiGraph` input the copy is a `MultiGraph` and the
    stored keys are not carried over: a key is unique per unordered pair on an
    undirected multigraph, so mutual arcs that happen to share a key would
    fold there too; letting networkx assign the keys keeps both, and nothing
    downstream reads the key.

    A fresh copy per query rather than a cached one: `_filter_graph_by_context`
    already copies per query when a filter applies, and the copy shares node
    data dicts with `G`, so only the edge dicts are duplicated.
    """
    if not G.is_directed():
        return G
    H = nx.MultiGraph() if G.is_multigraph() else nx.Graph()
    H.graph.update(G.graph)
    H.add_nodes_from(G.nodes(data=True))
    for u, v, d in G.edges(data=True):
        H.add_edge(u, v, **{**d, "_src": d.get("_src", u), "_tgt": d.get("_tgt", v)})
    return H

def _query_graph_text(
    G: nx.Graph,
    question: str,
    *,
    mode: str = "bfs",
    depth: int = 3,
    token_budget: int = 2000,
    context_filters: list[str] | None = None,
    graph_path: str | None = None,
    seeds: list[str] | None = None,
    seed_root: Path | None = None,
) -> str:
    unresolved: list[str] = []
    if seeds:
        from graph_fy.affected import resolve_seed_outcome
        start_nodes: list[str] = []
        ambiguous_refusals: list[str] = []
        for value in seeds:
            nid, rivals = resolve_seed_outcome(G, value, seed_root)
            if nid is None:
                if rivals:
                    refusal = _ambiguity_message(G, value, rivals)
                    if refusal not in ambiguous_refusals:
                        ambiguous_refusals.append(refusal)
                elif value not in unresolved:
                    unresolved.append(value)
            elif nid not in start_nodes:
                start_nodes.append(nid)
        if not start_nodes:
            if ambiguous_refusals:
                return "\n".join(ambiguous_refusals)
            return "No unique node match for --seed: " + ", ".join(seeds)
    else:
        terms = _query_terms(question)
        score_fn = _get_serve_attr("_score_query", _score_query)
        qs = score_fn(G, terms, collect_per_term_seeds=True)
        best_seed_by_term = qs.best_seed_by_term
        intent = {t for t in best_seed_by_term if t in _RELATIONAL_INTENT_TERMS}
        if intent and any(t not in _RELATIONAL_INTENT_TERMS for t in terms):
            best_seed_by_term = {
                t: nid for t, nid in best_seed_by_term.items() if t not in intent
            }
        pick_fn = _get_serve_attr("_pick_seeds", _pick_seeds)
        start_nodes = pick_fn(qs.ranked, G=G, best_seed_by_term=best_seed_by_term)
        if not start_nodes:
            return "No matching nodes found."
    resolved_filters, filter_source = _resolve_context_filters(question, context_filters)
    traversal_graph = _filter_graph_by_context(_traversal_view(G), resolved_filters)
    nodes, edges = _dfs(traversal_graph, start_nodes, depth) if mode == "dfs" else _bfs(traversal_graph, start_nodes, depth)
    header_parts = [
        f"Traversal: {mode.upper()} depth={depth}",
        f"Start: {[G.nodes[n].get('label', n) for n in start_nodes]}",
    ]
    if unresolved:
        header_parts.append(f"Unresolved seeds: {unresolved}")
    if graph_path:
        header_parts.insert(0, f"Graph: {_display_graph_path(graph_path)} "
                               f"({G.number_of_nodes()} nodes)")
    if resolved_filters:
        header_parts.append(f"Context: {', '.join(resolved_filters)} ({filter_source})")
    header_parts.append(f"{len(nodes)} nodes found")
    header = " | ".join(header_parts) + "\n\n"
    return header + _subgraph_to_text(traversal_graph, nodes, edges, token_budget, seeds=start_nodes)


def _resolve_path_scoped_symbol(G: nx.Graph, path_part: str, symbol_part: str) -> list[str]:
    """Nodes whose source_file matches path_part and label/id matches symbol_part.

    Backs the `path::Symbol` query form (#3485): a bare path resolves to the
    FILE node (`_find_node_tiers`'s own `source_exact` tier, which prefers
    the file over its members once #2032-disambiguated), and a bare symbol
    name can be ambiguous across files -- the same-named local declaration
    guard from #3176 exists for exactly that case, and its own suggested
    retry ("the repo-relative path") pointed at a form that resolved to the
    wrong node or nothing at all, since no prior tier combined a path with
    a label. This combines both constraints in one query, so a specific
    symbol in a specific file is reachable without needing its opaque id.
    """
    path_tokens = " ".join(_search_tokens(path_part))
    norm_path_query = _strip_diacritics(path_part).lower().strip()
    symbol_term = " ".join(_search_tokens(symbol_part))
    norm_symbol_query = _strip_diacritics(symbol_part).lower().strip()
    if not (path_tokens or norm_path_query) or not (symbol_term or norm_symbol_query):
        return []
    candidate_ids = _trigram_candidates(G, [symbol_term, norm_symbol_query])
    node_iter = (
        G.nodes(data=True) if candidate_ids is None
        else ((nid, G.nodes[nid]) for nid in candidate_ids)
    )
    matches: list[str] = []
    for nid, d in node_iter:
        source_file = d.get("source_file") or ""
        source_tokens = " ".join(_search_tokens(source_file))
        norm_source = _strip_diacritics(source_file).lower().strip()
        if not (
            source_tokens == path_tokens
            or norm_source == norm_path_query
            or (norm_path_query and norm_source.endswith("/" + norm_path_query))
            or (path_tokens and source_tokens.endswith(" " + path_tokens))
        ):
            continue
        norm_label = d.get("norm_label") or _strip_diacritics(d.get("label") or "").lower()
        bare_label = norm_label.rstrip("()")
        label_tokens = " ".join(_search_tokens(d.get("label") or ""))
        nid_lower = nid.lower()
        if (
            symbol_term == norm_label or symbol_term == bare_label
            or symbol_term == label_tokens or symbol_term == nid_lower
            or norm_symbol_query == norm_label or norm_symbol_query == bare_label
        ):
            matches.append(nid)
    return matches


def _label_has_literal_exact_match(G: nx.Graph, term: str, norm_query: str) -> bool:
    """Does the RAW, unsplit query already exact-match some node's own label/id?

    Mirrors the `exact` tier's own condition below, run early and standalone so
    `_find_node_tiers` can tell a literal `::`-bearing label (Rust modules, C++
    namespaces) from a deliberately path-scoped query before choosing between
    them. A real label essentially never equals a whole `path::symbol` string
    verbatim, so this is a safe way to prefer the literal interpretation
    whenever one genuinely exists.
    """
    candidate_ids = _trigram_candidates(G, [term, norm_query])
    node_iter = (
        G.nodes(data=True) if candidate_ids is None
        else ((nid, G.nodes[nid]) for nid in candidate_ids)
    )
    for nid, d in node_iter:
        norm_label = d.get("norm_label") or _strip_diacritics(d.get("label") or "").lower()
        bare_label = norm_label.rstrip("()")
        label_tokens = " ".join(_search_tokens(d.get("label") or ""))
        nid_lower = nid.lower()
        nid_norm = nid_lower if nid.isascii() else _strip_diacritics(nid).lower()
        if (
            term == norm_label or term == bare_label or term == label_tokens or term == nid_lower
            or norm_query == norm_label or norm_query == bare_label or norm_query == nid_norm
        ):
            return True
    return False


# `pkg.mod.func`, `pkg.mod.func()` or `pkg.mod:func` (#4366).
_PY_QUALIFIED_RE = re.compile(r"^([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)[.:]([A-Za-z_]\w*)(?:\(\))?$")


def _resolve_python_qualified(G: nx.Graph, label: str) -> list[str]:
    """Nodes named by a dotted Python symbol such as `pkg.mod.func` (#4366)."""
    qualified = _PY_QUALIFIED_RE.match(label.strip())
    if not qualified:
        return []
    module_path = qualified.group(1).replace(".", "/")
    for path_part in (f"{module_path}.py", f"{module_path}/__init__.py"):
        scoped = _resolve_path_scoped_symbol(G, path_part, qualified.group(2))
        if scoped:
            return scoped
    return []


# Owner -> member relations a `Type.Member` query walks: `method` for methods,
# `defines` for fields and C++ in-class declarations, `contains` for nested types.
_TYPE_MEMBER_RELATIONS = frozenset({"method", "defines", "contains"})

# `Type.Member`, `Outer.Inner.Member` or `Type.Member()` (#4884).
_QUALIFIED_MEMBER_RE = re.compile(r"^([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\.([A-Za-z_]\w*)(?:\(\))?$")


def _symbol_name(d: dict) -> str:
    """A node's label folded to its bare name, so the member `.Build()` reads `build`."""
    norm_label = d.get("norm_label") or _strip_diacritics(d.get("label") or "").lower()
    return norm_label.strip().removeprefix(".").removesuffix("()")


def _split_qualified_member(label: str) -> tuple[list[str], str] | None:
    """`(owner chain, member)` of a `Type.Member` query, folded, or None for another form."""
    qualified = _QUALIFIED_MEMBER_RE.match(label.strip())
    if not qualified:
        return None
    owners = [_strip_diacritics(p).lower() for p in qualified.group(1).split(".")]
    return owners, _strip_diacritics(qualified.group(2)).lower()


def _named_nodes(G: nx.Graph, name: str) -> list[str]:
    candidate_ids = _trigram_candidates(G, [name])
    node_iter = (
        G.nodes(data=True) if candidate_ids is None
        else ((nid, G.nodes[nid]) for nid in candidate_ids)
    )
    return [nid for nid, d in node_iter if _symbol_name(d) == name]


def _membership_neighbors(G: nx.Graph, nid: str, *, members: bool) -> list[str]:
    """The members of *nid* (``members=True``) or the nodes that own it.

    Direction comes from the edge's `_src`/`_tgt` markers (#2309, and the CLI
    loaders that read a graph undirected stamp them on every link), else from
    the stored arc of a directed graph. An undirected edge without markers says
    nothing about which end owns the other, so it is skipped: counting it both
    ways would let a member pose as its type's owner.
    """
    if isinstance(G, nx.DiGraph):
        edges = list(G.out_edges(nid, data=True)) + list(G.in_edges(nid, data=True))
    else:
        edges = list(G.edges(nid, data=True))
    found: dict[str, None] = {}
    for u, v, d in edges:
        if d.get("relation") not in _TYPE_MEMBER_RELATIONS:
            continue
        if "_src" in d and "_tgt" in d:
            owner, member = d["_src"], d["_tgt"]
        elif isinstance(G, nx.DiGraph):
            owner, member = u, v
        else:
            continue
        if (owner if members else member) != nid:
            continue
        other = member if members else owner
        if other != nid:
            found.setdefault(other)
    return list(found)


def _enclosed_by(G: nx.Graph, nid: str, outer: list[str]) -> bool:
    """Is *nid* nested in types named by *outer*, outermost first?"""
    if not outer:
        return True
    return any(
        _symbol_name(G.nodes[parent]) == outer[-1] and _enclosed_by(G, parent, outer[:-1])
        for parent in _membership_neighbors(G, nid, members=False)
    )


def _qualified_member_owners(G: nx.Graph, qualifiers: list[str]) -> list[str]:
    """Nodes named `qualifiers[-1]` that own members, nested as the rest of the chain says."""
    return [
        owner for owner in _named_nodes(G, qualifiers[-1])
        if _membership_neighbors(G, owner, members=True)
        and _enclosed_by(G, owner, qualifiers[:-1])
    ]


def _members_named(G: nx.Graph, owners: list[str], member: str) -> list[str]:
    hits: dict[str, None] = {}
    for owner in owners:
        for nid in _membership_neighbors(G, owner, members=True):
            if _symbol_name(G.nodes[nid]) == member:
                hits.setdefault(nid)
    return list(hits)


def _names_source_file(G: nx.Graph, label: str) -> bool:
    """Is *label* a file name (`utils.py`) or path some node was extracted from?

    Case-insensitive, like the `source_exact` tier's own path match.
    """
    def fold(text: str) -> str:
        return _strip_diacritics(text.strip().replace("\\", "/")).lower()

    query = fold(label)
    for _nid, d in G.nodes(data=True):
        source = fold(str(d.get("source_file") or ""))
        if source and (source == query or source.endswith("/" + query)):
            return True
    return False


def _resolve_qualified_member(G: nx.Graph, label: str) -> list[str]:
    """Member nodes named by `Type.Member` through their declaring type (#4884).

    A file name such as `config.json` has the same shape, and names the file
    even when a `Config` type declares a `Json` member, so it resolves nothing.
    A namespace qualifier (`Acme.Io.Type.Member`) matches nothing either: the
    file, not the namespace node, owns the type, so only enclosing types can
    qualify it.
    """
    split = _split_qualified_member(label)
    if not split or _names_source_file(G, label):
        return []
    qualifiers, member = split
    return _members_named(G, _qualified_member_owners(G, qualifiers), member)


def _no_member_match_message(G: nx.Graph, label: str) -> str | None:
    """Refusal for a `Type.Member` endpoint whose type declares no such member (#4884).

    Scoring the query instead lands on the type itself, so a path to the type
    reads as a path to the member. Returns None when the query is a node's own
    id or label, or a file name, or when no type of that name owns members:
    those keep their ordinary match. Same-named members of a type with that bare
    name (a namespace-qualified query, say) are listed for a retry.
    """
    split = _split_qualified_member(label)
    if not split:
        return None
    term = " ".join(_search_tokens(label))
    norm_query = _strip_diacritics(label).lower().strip()
    if _label_has_literal_exact_match(G, term, norm_query) or _names_source_file(G, label):
        return None
    qualifiers, member = split
    bare_owners = _qualified_member_owners(G, qualifiers[-1:])
    if not bare_owners:
        return None
    owner_text, _, member_text = label.strip().removesuffix("()").rpartition(".")
    msg = (
        f"No node matching '{sanitize_label(label)}' found; no type "
        f"'{sanitize_label(owner_text)}' declares '{sanitize_label(member_text)}'."
    )
    near = _members_named(G, bare_owners, member)
    if near:
        listing = "\n".join(
            f"  {G.nodes[n].get('source_file') or G.nodes[n].get('label') or n}\n    id: {n}"
            for n in near
        )
        msg += f"\n{listing}\nRetry with the full node id."
    return msg


def _find_node_tiers(
    G: nx.Graph, label: str
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Return match tiers in precedence order: (source_exact, exact, prefix, substring).

    Split out of `_find_node` so callers that must not guess between equally-good
    matches can inspect the winning tier alone. `_find_node` flattens these, and
    its consumers take `[0]` — which resolves by graph-iteration order when one
    tier holds several nodes from different files. See `find_node_ambiguity`.
    """
    term = " ".join(_search_tokens(label))
    # Punctuation-preserving normalized query. `term` tokenizes on \w+ (so
    # "blockStream.ts" -> "blockstream ts", space where the '.' was), but a node's
    # stored `norm_label` keeps punctuation ("blockstream.ts"). Matching only via
    # `term`/`label_tokens` works when the node label tokenizes the same way, but is
    # fragile if `label` and `norm_label` diverge. `norm_query` matches `norm_label`
    # symmetrically so an exactly-typed punctuated label always resolves (#1704).
    # `nid_norm` below extends that symmetry to node ids, which keep their
    # punctuation too and are compared raw against the tokenized `term` (#2467).
    norm_query = _strip_diacritics(str(label)).lower().strip()

    # `path::Symbol` restricts the label match to nodes defined in that
    # file (#3485) -- checked before the ordinary tiers below so a
    # deliberately path-scoped query never falls back to guessing among
    # same-named symbols in other files. Returned as source_exact (the
    # tier `find_node_ambiguity` already treats as maximally specific) so
    # existing callers need no changes; an empty result falls through to
    # ordinary matching rather than reporting no match outright, in case
    # "::" is meaningful some other way to a caller this was not designed
    # for. Skipped when the raw label already literally matches a node (a
    # native `::`-bearing label, e.g. Rust modules or C++ namespaces) so that
    # an unrelated file whose path happens to resemble the label's prefix
    # cannot hijack a query that was never meant to be path-scoped.
    if "::" in label and not _label_has_literal_exact_match(G, term, norm_query):
        path_part, _, symbol_part = label.partition("::")
        path_part, symbol_part = path_part.strip(), symbol_part.strip()
        if path_part and symbol_part:
            scoped = _resolve_path_scoped_symbol(G, path_part, symbol_part)
            if scoped:
                return scoped, [], [], []

    # A dotted Python symbol (`pkg.mod.func`, or the `pkg.mod:func` entry-point
    # form) names a module path plus a symbol.
    if _PY_QUALIFIED_RE.match(label.strip()) and not _label_has_literal_exact_match(G, term, norm_query):
        scoped = _resolve_python_qualified(G, label)
        if scoped:
            return scoped, [], [], []

    # A `Type.Member` reference through enclosing types (#4884).
    member_matches = _resolve_qualified_member(G, label)
    if member_matches and not _label_has_literal_exact_match(G, term, norm_query):
        return member_matches, [], [], []

    if not term:
        return [], [], [], []
    source_exact: list[str] = []
    exact: list[str] = []
    prefix: list[str] = []
    substring: list[str] = []
    # Trigram prefilter (graph-iteration order preserved so exact/prefix/substring
    # ordering — and thus matches[0] — is byte-identical to the full scan).
    candidate_ids = _trigram_candidates(G, [term, norm_query])
    node_iter = (
        G.nodes(data=True) if candidate_ids is None
        else ((nid, G.nodes[nid]) for nid in candidate_ids)
    )
    for nid, d in node_iter:
        norm_label = d.get("norm_label") or _strip_diacritics(d.get("label") or "").lower()
        bare_label = norm_label.rstrip("()")
        label_tokens = " ".join(_search_tokens(d.get("label") or ""))
        source_tokens = " ".join(_search_tokens(d.get("source_file") or ""))
        nid_lower = nid.lower()
        # `_strip_diacritics` is the identity on ASCII, so the NFKD fold is only
        # paid for ids that actually carry non-ASCII text.
        nid_norm = nid_lower if nid.isascii() else _strip_diacritics(nid).lower()
        if term == source_tokens:
            source_exact.append(nid)
        elif (
            term == norm_label or term == bare_label or term == label_tokens or term == nid_lower
            or norm_query == norm_label or norm_query == bare_label or norm_query == nid_norm
        ):
            exact.append(nid)
        elif (
            norm_label.startswith(term)
            or bare_label.startswith(term)
            or label_tokens.startswith(term)
            or nid_lower.startswith(term)
            or norm_label.startswith(norm_query)
            or bare_label.startswith(norm_query)
        ):
            prefix.append(nid)
        elif term in norm_label or term in label_tokens or norm_query in norm_label:
            substring.append(nid)

    # Exact-case tie-breaking (#4870)
    if len(exact) > 1:
        def _bare(nid: str) -> str:
            return str(G.nodes[nid].get("label") or "").strip().lstrip(".").removesuffix("()")
        wanted = str(label).strip().lstrip(".").removesuffix("()")
        same_case = [nid for nid in exact if _bare(nid) == wanted]
        if len(same_case) == 1 and all(_bare(nid).lower() == wanted.lower() for nid in exact):
            prefix = [nid for nid in exact if nid != same_case[0]] + prefix
            exact = same_case

    if source_exact:
        query_basename = _strip_diacritics(Path(label).name).lower()
        preferred = []
        for nid in source_exact:
            if str(G.nodes[nid].get("source_location", "")) != "L1":
                continue
            # File-node label is the bare basename OR a directory-qualified form
            # from the #2032 disambiguation pass (e.g. "process-order/index.ts").
            lbl = _strip_diacritics(str(G.nodes[nid].get("label") or "")).lower()
            if lbl == query_basename or lbl.endswith("/" + query_basename):
                preferred.append(nid)
        if len(preferred) == 1:
            source_exact = preferred + [nid for nid in source_exact if nid != preferred[0]]

    return source_exact, exact, prefix, substring


def _find_node(G: nx.Graph, label: str) -> list[str]:
    """Return node IDs whose label or ID matches the search term (diacritic-insensitive).

    Results are ordered by precedence: exact source-file path match first, then
    exact (label/ID) match, then prefix match, then substring match. Node-ID exact
    matches are grouped with label exact matches.
    """
    source_exact, exact, prefix, substring = _find_node_tiers(G, label)
    return source_exact + exact + prefix + substring


def find_node_ambiguity(G: nx.Graph, label: str) -> list[str]:
    """Return rival candidates when the winning match tier spans several source files.

    `_find_node` ranks matches but never reports that a tie was broken, so callers
    taking `[0]` present one arbitrary file as the answer. Two workspaces that each
    define `MetricsPort` put both nodes in the same `exact` tier, separated only by
    `G.nodes()` iteration order — reorder the graph and the same query answers with
    a different file, equally confidently.

    Returns one representative node id per distinct source file when the winning
    tier is split that way, else `[]`. Several matches *within one file* (a file
    node plus its members) are ordinary precedence, not ambiguity, and return `[]`.

    `_disambiguate_file_node_labels` (#2032) already relabels colliding *file*
    nodes; this covers the symbol case it does not reach.
    """
    for tier in _find_node_tiers(G, label):
        if not tier:
            continue
        by_source: dict[str, str] = {}
        for nid in tier:
            source = str(G.nodes[nid].get("source_file") or "")
            by_source.setdefault(source, nid)
        return list(by_source.values()) if len(by_source) > 1 else []
    return []


def _node_arg(arguments: dict) -> str:
    """Extract a node label or id from arguments, accepting 'label', 'node_id', or 'id'."""
    v = arguments.get("label") or arguments.get("node_id") or arguments.get("id") or ""
    return v if isinstance(v, str) else str(v)


def _int_arg(
    arguments: dict,
    key: str,
    default: int,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    """Extract an integer argument, treating None as default and optionally clamping."""
    raw = arguments.get(key)
    val = int(default if raw is None else raw)
    if min_val is not None and val < min_val:
        val = min_val
    if max_val is not None and val > max_val:
        val = max_val
    return val


def _resolve_single_node(G: nx.Graph, label: str) -> tuple[str | None, str | None]:
    """Shared node resolution for the get_node / get_neighbors tools.

    Returns ``(node_id, None)`` when *label* resolves to a single winner via the
    tiered `_find_node` ranking, or ``(None, message)`` when there is no match or
    the winning tier spans several source files. Routing both tools through this
    keeps get_node from silently returning a `G.nodes()` iteration-order match for
    a hub name while get_neighbors reports the same lookup as ambiguous (#ADR-0001).
    """
    if label in G:
        return label, None
    matches = _find_node(G, label)
    if not matches:
        return None, f"No node matching '{label}' found."
    rivals = find_node_ambiguity(G, label)
    if rivals:
        return None, _ambiguity_message(G, label, rivals)
    return matches[0], None


_AMBIGUOUS = "Ambiguous: "


def _is_ambiguity_refusal(message: str | None) -> bool:
    """True for a refusal that lists candidates, False for a miss (no node matched)."""
    return message is not None and message.startswith(_AMBIGUOUS)


def _ambiguity_message(G: nx.Graph, label: str, rivals: list[str]) -> str:
    several_repos = len({str(G.nodes[r].get("repo") or "") for r in rivals}) > 1

    def where(r: str) -> str:
        source = G.nodes[r].get("source_file") or ""
        repo = G.nodes[r].get("repo")
        return f"{repo}/{source}" if several_repos and repo and source else source

    listing = "\n".join(f"  {where(r) or r}\n    id: {r}" for r in rivals)
    symbol = G.nodes[rivals[0]].get("label") or label
    sources = [str(G.nodes[r].get("source_file") or "") for r in rivals]
    if any(sources.count(src) > 1 for src in sources if src):
        retry = ("Retry with the full node id: the same path exists in more than one repo, "
                 "so a path cannot tell them apart.")
    else:
        retry = (f"Retry with path::symbol using one of the paths above (e.g. "
                 f"<path>::{symbol}) or the full node id.")
    return (
        f"Ambiguous: '{label}' matches {len(rivals)} nodes in different files.\n"
        f"{listing}\n"
        f"{retry}"
    )


def _no_scoped_match_message(G: nx.Graph, path_part: str, symbol_part: str) -> str:
    """Refusal for a `file::symbol` endpoint whose file defines no such symbol (#4264)."""
    symbol_term = " ".join(_search_tokens(symbol_part))
    norm_symbol_query = _strip_diacritics(symbol_part).lower().strip()
    others: set[str] = set()
    for _nid, d in G.nodes(data=True):
        norm_label = d.get("norm_label") or _strip_diacritics(d.get("label") or "").lower()
        bare_label = norm_label.rstrip("()")
        label_tokens = " ".join(_search_tokens(d.get("label") or ""))
        if (
            symbol_term == norm_label or symbol_term == bare_label
            or symbol_term == label_tokens
            or norm_symbol_query == norm_label or norm_symbol_query == bare_label
        ):
            sf = d.get("source_file") or ""
            if sf:
                others.add(sf)
    msg = (
        f"No node matching '{path_part}::{symbol_part}' found; "
        f"{path_part} defines no '{symbol_part}'."
    )
    if others:
        msg += "\n" + "\n".join(f"  defined in {s}" for s in sorted(others))
    return msg


def _resolve_path_endpoint(
    G: nx.Graph, query: str
) -> tuple[str | None, list[tuple[float, str]], str | None]:
    if query in G:
        return query, [], None
    source_exact, exact, _, _ = _find_node_tiers(G, query)
    hits = source_exact or exact
    if hits:
        rivals = find_node_ambiguity(G, query)
        if rivals:
            return None, [], _ambiguity_message(G, query, rivals)
        return hits[0], [], None
    path_part, sep, symbol_part = query.partition("::")
    if sep and path_part.strip() and symbol_part.strip():
        return None, [], _no_scoped_match_message(G, path_part.strip(), symbol_part.strip())
    no_member = _no_member_match_message(G, query)
    if no_member:
        return None, [], no_member
    terms = [t.lower() for t in query.split()]
    scored = _score_nodes(G, terms)
    if not scored:
        return None, [], None
    if not _query_uses_known_words(G, terms):
        return None, [], None
    return _pick_scored_endpoint(G, scored, query), scored, None


def _query_uses_known_words(G: nx.Graph, terms: list[str]) -> bool:
    """Whether every word of the query occurs in some node's name (#5079)."""
    tokens = list(dict.fromkeys(tok for t in terms for tok in _search_tokens(t)))
    if not tokens:
        return False
    for token in tokens:
        for nid, d in G.nodes(data=True):
            if token in _search_tokens(nid) or token in _search_tokens(d.get("label") or ""):
                break
        else:
            return False
    return True


def _path_weakest(hop_datas: list[list[dict]]):
    """The weakest hop of a path, or None when no hop carries confidence."""
    weakest = None
    for hop, datas in enumerate(hop_datas, 1):
        for d in datas or [{}]:
            for ev in edge_evidence(d):
                conf = ev.get("confidence")
                score = ev.get("confidence_score")
                if (
                    conf == "EXTRACTED"
                    or not isinstance(score, (int, float))
                    or isinstance(score, bool)
                    or not math.isfinite(score)
                ):
                    score = None
                rank = _CONFIDENCE_RANK.get(str(conf), 0)
                key = (rank, score is None, score or 0.0, hop)
                if weakest is None or key < weakest[0]:
                    weakest = (key, hop, d.get("relation") or "related", conf if rank else None, score)
    return weakest


def _path_confidence_line(hop_datas: list[list[dict]]) -> str:
    """Overall confidence of a path: its weakest hop (#4885)."""
    weakest = _path_weakest(hop_datas)
    if weakest is None:
        return ""
    _, hop, rel, conf, score = weakest
    if conf is None:
        return f"Path confidence: unknown (hop {hop}: {rel} has no confidence tag)"
    score_str = f", score {score:g}" if score is not None else ""
    return f"Path confidence: {conf} (weakest hop {hop}: {rel}{score_str})"


_MAX_SHORTEST_PATHS = 256


def _path_hop_datas(G: nx.Graph, path_nodes: list[str]) -> list[list[dict]]:
    """Per-hop edge-data lists for a node path, honouring `_src` direction markers."""
    hop_datas: list[list[dict]] = []
    for i in range(len(path_nodes) - 1):
        u, v = path_nodes[i], path_nodes[i + 1]
        fwd, bwd = [], []
        for a, b in ((u, v), (v, u)):
            if G.has_edge(a, b):
                for d in edge_datas(G, a, b):
                    (fwd if d.get("_src", a) == u else bwd).append(d)
        hop_datas.append(fwd or bwd)
    return hop_datas


def _path_confidence_key(hop_datas: list[list[dict]]):
    weakest = _path_weakest(hop_datas)
    return weakest[0] if weakest is not None else (-1, True, 0.0, 0)


def _path_hub_penalty(G: nx.Graph, path_nodes: list[str]) -> int:
    """Count of intermediate hops this path passes through a sourceless hub node (#5153)."""
    penalty = 0
    for nid in path_nodes[1:-1]:
        if not G.nodes[nid].get("source_file"):
            penalty += 1
    return penalty


def _weakest_shortest_path(
    search_graph: nx.Graph,
    G: nx.Graph,
    src_nid: str,
    tgt_nid: str,
    weight: str | None = None,
):
    """Among all shortest paths `src_nid` -> `tgt_nid`, the most conservative one (#4881, #5153)."""
    paths: list[list[str]] = []
    for p in nx.all_shortest_paths(search_graph, src_nid, tgt_nid, weight=weight):
        paths.append(p)
        if len(paths) > _MAX_SHORTEST_PATHS:
            break
    capped = len(paths) > _MAX_SHORTEST_PATHS
    if capped:
        paths = paths[:_MAX_SHORTEST_PATHS]
    chosen = min(
        paths,
        key=lambda p: (_path_hub_penalty(G, p), _path_confidence_key(_path_hop_datas(G, p))),
    )
    return chosen, len(paths), capped


def _confidence_tag(d: dict) -> str:
    """An edge's confidence label, with its stored score when it carries one (#4882)."""
    conf = str(d.get("confidence") or "")
    score = d.get("confidence_score")
    if (
        conf and conf != "EXTRACTED"
        and isinstance(score, (int, float)) and not isinstance(score, bool)
        and math.isfinite(score)
    ):
        return f"{conf} {score:.2f}"
    return conf


def _import_cycles_text(G: nx.Graph, arguments: dict) -> str:
    """Body of the `import_cycles` MCP tool (module-level so tests can call it
    without an mcp install)."""
    from graph_fy.analyze import find_import_cycles, format_import_cycles_text

    max_cycle_length = _int_arg(arguments, "max_cycle_length", 5, min_val=1)
    top_n = _int_arg(arguments, "top_n", 20, min_val=0)
    cycles = find_import_cycles(G, max_cycle_length=max_cycle_length, top_n=top_n)
    return format_import_cycles_text(cycles)


def _shortest_path_text(G: nx.Graph, arguments: dict) -> str:
    """Body of the `shortest_path` MCP tool (module-level so tests can call it
    without an mcp install).

    Directed by default (#2487): the returned path must follow stored
    caller→callee direction; pass ``undirected=True`` to ignore it.
    """
    src_nid, src_scored, src_err = _resolve_path_endpoint(G, arguments["source"])
    if src_err:
        return src_err
    if src_nid is None:
        return f"No node matching source '{arguments['source']}' found."
    tgt_nid, tgt_scored, tgt_err = _resolve_path_endpoint(G, arguments["target"])
    if tgt_err:
        return tgt_err
    if tgt_nid is None:
        return f"No node matching target '{arguments['target']}' found."
    if src_nid == tgt_nid:
        return (
            f"'{arguments['source']}' and '{arguments['target']}' both resolved to "
            f"the same node '{src_nid}'. Use a more specific label or the exact node ID."
        )
    warnings: list[str] = []
    for name, scored, nid in (
        ("source", src_scored, src_nid),
        ("target", tgt_scored, tgt_nid),
    ):
        if len(scored) >= 2 and nid == scored[0][1]:
            top, runner = scored[0][0], scored[1][0]
            if top > 0 and (top - runner) / top < 0.10:
                warnings.append(
                    f"warning: {name} match was ambiguous "
                    f"(top score {top:g}, runner-up {runner:g})"
                )
    max_hops = _int_arg(arguments, "max_hops", 8, min_val=1)
    undirected = bool(arguments.get("undirected", False))
    weighted = bool(arguments.get("weighted", True))
    try:
        from graph_fy.retrieval import get_canonical_search_graph
        view = get_canonical_search_graph(G, undirected=undirected, weighted=weighted)
        weight_attr = "weight" if weighted else None
        path_nodes, n_routes, routes_capped = _weakest_shortest_path(
            view, G, src_nid, tgt_nid, weight=weight_attr
        )
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        src_label = G.nodes[src_nid].get("label", src_nid)
        tgt_label = G.nodes[tgt_nid].get("label", tgt_nid)
        if undirected:
            return f"No path found between '{src_label}' and '{tgt_label}'."
        return (
            f"No directed path found between '{src_label}' and '{tgt_label}'. "
            "Retry with undirected=true to search ignoring edge direction."
        )
    hops = len(path_nodes) - 1
    if hops > max_hops:
        return f"Path exceeds max_hops={max_hops} ({hops} hops found)."
    segments = []
    hop_datas: list[list[dict]] = []
    for i in range(len(path_nodes) - 1):
        u, v = path_nodes[i], path_nodes[i + 1]
        fwd, bwd = [], []
        for a, b in ((u, v), (v, u)):
            if G.has_edge(a, b):
                for d in edge_datas(G, a, b):
                    (fwd if d.get("_src", a) == u else bwd).append(d)
        datas = fwd or bwd
        hop_datas.append(datas)
        forward = bool(fwd)
        rels = sorted({d.get("relation") for d in datas if d.get("relation")})
        rel = "/".join(rels) if rels else "related"
        confs = sorted({_confidence_tag(e) for d in datas for e in edge_evidence(d) if e.get("confidence")})
        conf_str = f" [{'/'.join(confs)}]" if confs else ""
        if i == 0:
            segments.append(G.nodes[u].get("label", u))
        if forward:
            segments.append(f"--{rel}{conf_str}--> {G.nodes[v].get('label', v)}")
        else:
            segments.append(f"<--{rel}{conf_str}-- {G.nodes[v].get('label', v)}")
    prefix = ("\n".join(warnings) + "\n") if warnings else ""
    summary = _path_confidence_line(hop_datas)
    if n_routes > 1 and summary:
        summary += f" (weakest of {'256+' if routes_capped else n_routes} equal-length routes)"
    return (
        prefix + f"Shortest path ({hops} hops):\n  " + " ".join(segments)
        + (f"\n{summary}" if summary else "")
    )


def _filter_blank_stdin() -> None:
    """Filter blank lines from stdin before MCP reads it.

    Some MCP clients (Claude Desktop, etc.) send blank lines between JSON
    messages. The MCP stdio transport tries to parse every line as a
    JSONRPCMessage, so a bare newline triggers a Pydantic ValidationError.
    This installs an OS-level pipe that relays stdin while dropping blanks.
    """
    r_fd, w_fd = os.pipe()
    saved_fd = os.dup(sys.stdin.fileno())

    def _relay() -> None:
        try:
            with open(saved_fd, "rb") as src, open(w_fd, "wb") as dst:
                for line in src:
                    if line.strip():
                        dst.write(line)
                        dst.flush()
        except Exception:
            pass

    threading.Thread(target=_relay, daemon=True).start()
    os.dup2(r_fd, sys.stdin.fileno())
    os.close(r_fd)
    sys.stdin = open(0, "r", closefd=False)


def _community_header(cid: int, community_name) -> str:
    # Header for get_community: "Community N — Name", matching get_node / query
    # output which read the community_name attribute to_json writes onto nodes.
    # Skip the name when it is just the "Community N" placeholder (written for
    # unnamed communities) so the header never reads "Community 12 — Community 12";
    # also falls back to the bare id when there is no name. Name is sanitised
    # (F-010) like every other LLM-derived field.
    base = f"Community {cid}"
    if community_name:
        clean = sanitize_label(str(community_name))
        if clean and clean != base:
            return f"{base} — {clean}"
    return base

