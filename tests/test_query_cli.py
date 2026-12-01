"""Tests for graph_fy query CLI context filtering."""
from __future__ import annotations

import json

import networkx as nx
from networkx.readwrite import json_graph

import graph_fy.__main__ as mainmod


def _write_graph(tmp_path):
    G = nx.Graph()
    G.add_node("n1", label="extract", source_file="extract.py", source_location="L10", community=0)
    G.add_node("n2", label="cluster", source_file="cluster.py", source_location="L5", community=0)
    G.add_node("n3", label="build", source_file="build.py", source_location="L1", community=1)
    G.add_edge("n1", "n2", relation="calls", confidence="EXTRACTED", context="call")
    G.add_edge("n2", "n3", relation="imports", confidence="EXTRACTED", context="import")
    graph_path = tmp_path / "graph.json"
    graph_path.write_text(json.dumps(json_graph.node_link_data(G, edges="links")))
    return graph_path


def test_query_cli_explicit_context_filter(monkeypatch, tmp_path, capsys):
    graph_path = _write_graph(tmp_path)
    monkeypatch.setattr(mainmod, "_check_skill_version", lambda _: None)
    monkeypatch.setattr(
        mainmod.sys,
        "argv",
        ["graph_fy", "query", "extract", "--context", "call", "--graph", str(graph_path)],
    )
    mainmod.main()
    out = capsys.readouterr().out
    assert "Context: call (explicit)" in out
    assert "cluster" in out
    assert "build" not in out


def test_query_cli_heuristic_context_filter(monkeypatch, tmp_path, capsys):
    graph_path = _write_graph(tmp_path)
    monkeypatch.setattr(mainmod, "_check_skill_version", lambda _: None)
    monkeypatch.setattr(
        mainmod.sys,
        "argv",
        ["graph_fy", "query", "who calls extract", "--graph", str(graph_path)],
    )
    mainmod.main()
    out = capsys.readouterr().out
    assert "Context: call (heuristic)" in out
    assert "cluster" in out
    assert "build" not in out


def _write_calls_graph(tmp_path):
    """A single directed `calls` edge on an (on-disk) undirected graph.json,

    the standard `graph_fy extract`/`update` output shape (`"directed":
    false`, direction implied only by each link's source/target).
    """
    G = nx.Graph()
    G.add_node("caller", label="caller_fn", source_file="a.py", source_location="L1", community=0)
    G.add_node("callee", label="callee_fn", source_file="b.py", source_location="L1", community=1)
    G.add_edge("caller", "callee", relation="calls", confidence="EXTRACTED", context="call")
    graph_path = tmp_path / "graph.json"
    graph_path.write_text(json.dumps(json_graph.node_link_data(G, edges="links")))
    return graph_path


def test_query_cli_preserves_calls_direction_when_seeded_on_callee(monkeypatch, tmp_path, capsys):
    """`graph_fy query` must render `calls` edges caller->callee regardless of
    which endpoint the query term matches first.

    The graph `query` loads is undirected (so BFS/DFS can explore both
    callers and callees of the seed), so `G.neighbors()` returns `caller_fn`
    as a neighbor of `callee_fn` with no direction of its own. Before the
    fix, the renderer assumed the BFS/DFS visit order (u, v) was the edge's
    (source, target), so seeding on the callee printed the edge backwards:
    "callee_fn --calls--> caller_fn". graph.json's `source`/`target` for this
    edge stay correct on disk either way; only the query rendering was wrong.
    """
    graph_path = _write_calls_graph(tmp_path)
    monkeypatch.setattr(mainmod, "_check_skill_version", lambda _: None)
    monkeypatch.setattr(
        mainmod.sys,
        "argv",
        ["graph_fy", "query", "callee_fn", "--graph", str(graph_path)],
    )
    mainmod.main()
    out = capsys.readouterr().out
    assert "caller_fn --calls" in out
    assert "callee_fn --calls" not in out


def test_query_cli_preserves_calls_direction_when_seeded_on_caller(monkeypatch, tmp_path, capsys):
    """Same edge, seeded from the caller side — must stay correct too."""
    graph_path = _write_calls_graph(tmp_path)
    monkeypatch.setattr(mainmod, "_check_skill_version", lambda _: None)
    monkeypatch.setattr(
        mainmod.sys,
        "argv",
        ["graph_fy", "query", "caller_fn", "--graph", str(graph_path)],
    )
    mainmod.main()
    out = capsys.readouterr().out
    assert "caller_fn --calls" in out
    assert "callee_fn --calls" not in out


def test_query_cli_rejects_oversized_graph(monkeypatch, tmp_path, capsys):
    """#F4: query CLI must refuse to parse a graph.json that exceeds the cap."""
    import pytest

    graph_path = _write_graph(tmp_path)
    monkeypatch.setattr(mainmod, "_check_skill_version", lambda _: None)
    monkeypatch.setattr("graph_fy.security._MAX_GRAPH_FILE_BYTES", 16)
    monkeypatch.setattr(
        mainmod.sys,
        "argv",
        ["graph_fy", "query", "extract", "--graph", str(graph_path)],
    )
    with pytest.raises(SystemExit):
        mainmod.main()
    err = capsys.readouterr().err
    assert "exceeds" in err
    assert "byte cap" in err


def test_query_cli_no_tests_and_exclude_flags(monkeypatch, tmp_path, capsys):
    """#5598: --no-tests and --exclude filter out matching source_file nodes before traversal."""
    G = nx.Graph()
    G.add_node("n1", label="core_fn", source_file="src/core.py", source_location="L1", community=0)
    G.add_node("n2", label="test_core_fn", source_file="tests/test_core.py", source_location="L1", community=0)
    G.add_node("n3", label="vendor_fn", source_file="vendor/lib.py", source_location="L1", community=0)
    G.add_edge("n1", "n2", relation="calls", confidence="EXTRACTED")
    G.add_edge("n1", "n3", relation="calls", confidence="EXTRACTED")
    gp = tmp_path / "graph.json"
    gp.write_text(json.dumps(json_graph.node_link_data(G, edges="links")))

    monkeypatch.setattr(mainmod, "_check_skill_version", lambda _: None)
    monkeypatch.setattr(
        mainmod.sys,
        "argv",
        ["graph_fy", "query", "core_fn", "--no-tests", "--exclude", "^vendor/", "--graph", str(gp)],
    )
    mainmod.main()
    out = capsys.readouterr().out
    assert "core_fn" in out
    assert "test_core_fn" not in out
    assert "vendor_fn" not in out


def test_cycles_and_section_cli(monkeypatch, tmp_path, capsys):
    """#5513 & #5166: `graph_fy cycles` and `graph_fy section` CLI commands."""
    md = tmp_path / "README.md"
    md.write_text("# Intro\nHello section world.\n\n# Next\nOther text.\n", encoding="utf-8")

    G = nx.DiGraph()
    G.add_node("a", label="a.py", source_file="a.py", file_type="code")
    G.add_node("b", label="b.py", source_file="b.py", file_type="code")
    G.add_node("sec_intro", label="Intro", source_file="README.md", source_location="L1", file_type="document", node_kind="heading")
    G.add_edge("a", "b", relation="imports_from", source_file="a.py")
    G.add_edge("b", "a", relation="imports_from", source_file="b.py")
    out_dir = tmp_path / "graph_fy_out"
    out_dir.mkdir()
    gp = out_dir / "graph.json"
    gp.write_text(json.dumps(json_graph.node_link_data(G, edges="links")), encoding="utf-8")

    monkeypatch.setattr(mainmod, "_check_skill_version", lambda _: None)
    monkeypatch.setattr(mainmod.sys, "argv", ["graph_fy", "cycles", "--graph", str(gp)])
    mainmod.main()
    cycles_out = capsys.readouterr().out
    assert "a.py -> b.py -> a.py" in cycles_out

    monkeypatch.setattr(mainmod.sys, "argv", ["graph_fy", "section", "Intro", "--graph", str(gp)])
    mainmod.main()
    sec_out = capsys.readouterr().out
    assert "Section: Intro" in sec_out
    assert "Hello section world." in sec_out
    assert "Other text." not in sec_out
