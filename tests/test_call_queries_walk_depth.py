"""``callers_of`` and ``callees_of`` walk more than one hop when given ``depth``.

``depth=1`` (the default) answers exactly as before. Past it, each row carries
``depth`` and ``via``, each node is listed once at its nearest hop so a cycle
ends the walk, a row is a guess when any hop on its way is one, and the walk
stops at ``_MAX_CALL_DEPTH`` hops, ``_MAX_CALL_DEPTH_NODES`` expanded nodes and
``_MAX_CALL_DEPTH_RESULTS`` rows shown.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections import Counter
from unittest.mock import patch

import pytest

from code_review_graph import cli, main
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools import query, query_graph

_CHAIN_LENGTH = 8

_FILES = {
    # root_fn -> top -> mid -> leaf
    "chain.py": (
        "def leaf():\n    return 1\n\n\n"
        "def mid():\n    return leaf()\n\n\n"
        "def top():\n    return mid()\n\n\n"
        "def root_fn():\n    return top()\n"
    ),
    # ping <-> pong, entered from start.
    "cycle.py": (
        "def ping(n):\n    return pong(n - 1) if n else 0\n\n\n"
        "def pong(n):\n    return ping(n - 1) if n else 0\n\n\n"
        "def start():\n    return ping(3)\n"
    ),
    "selfrec.py": (
        "def fact(n):\n    return n * fact(n - 1) if n else 1\n\n\n"
        "def use_fact():\n    return fact(3)\n"
    ),
    # d1 calls d0, d2 calls d1, ... so callers of d0 run eight hops deep.
    "long.py": "def d0():\n    return 0\n" + "".join(
        f"\n\ndef d{i}():\n    return d{i - 1}()\n" for i in range(1, _CHAIN_LENGTH)
    ),
    # Three callers of one function, for the node and row limits.
    "fan.py": (
        "def hub():\n    return 0\n\n\n"
        "def f1():\n    return hub()\n\n\n"
        "def f2():\n    return hub()\n\n\n"
        "def f3():\n    return hub()\n\n\n"
        "def g1():\n    return f1() + f2()\n\n\n"
        "def g2():\n    return f2() + f3()\n"
    ),
}


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> str:
    root = tmp_path_factory.mktemp("call-depth").resolve()
    for relative, text in _FILES.items():
        (root / relative).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()
    return str(root)


def _names(result: dict) -> list[str]:
    return [row["name"] for row in result["results"]]


def _by_name(result: dict) -> dict[str, dict]:
    return {row["name"]: row for row in result["results"]}


class TestOneHopIsUnchanged:
    @pytest.mark.parametrize("pattern, target", [
        ("callers_of", "leaf"), ("callees_of", "root_fn"), ("callers_of", "hub"),
        ("callers_of", "fact"), ("callees_of", "ping"),
    ])
    @pytest.mark.parametrize("detail_level", ["standard", "minimal"])
    def test_depth_one_is_the_default_answer(self, repo, pattern, target, detail_level):
        default = query_graph(pattern, target, repo, detail_level=detail_level)
        explicit = query_graph(pattern, target, repo, detail_level=detail_level, depth=1)

        assert explicit == default
        assert "depth" not in default
        assert all("depth" not in row and "via" not in row for row in default["results"])


class TestDepthTwoAndThree:
    def test_callers_two_hops(self, repo):
        result = query_graph("callers_of", "leaf", repo, depth=2)

        rows = _by_name(result)
        assert set(rows) == {"mid", "top"}
        assert "depth" not in rows["mid"]
        assert rows["top"]["depth"] == 2
        assert rows["top"]["via"] == rows["mid"]["qualified_name"]
        assert result["depth"] == 2
        assert result["nodes_by_depth"] == {"1": 1, "2": 1}
        assert "within 2 hop(s)" in result["summary"]
        assert "depth_capped" not in result
        # Each row keeps its own edge, and the call site is where top calls mid.
        assert result["edges"][1]["source"].endswith("::top")
        assert rows["top"]["call_site"]["line"] == 10

    def test_callers_three_hops(self, repo):
        result = query_graph("callers_of", "leaf", repo, depth=3)

        rows = _by_name(result)
        assert set(rows) == {"mid", "top", "root_fn"}
        assert rows["root_fn"]["depth"] == 3
        assert rows["root_fn"]["via"] == rows["top"]["qualified_name"]
        assert result["nodes_by_depth"] == {"1": 1, "2": 1, "3": 1}
        assert result["resolution_split"] == {"direct": 3, "unresolved": 0}

    def test_callees_three_hops(self, repo):
        result = query_graph("callees_of", "root_fn", repo, depth=3)

        rows = _by_name(result)
        assert set(rows) == {"top", "mid", "leaf"}
        assert rows["mid"]["depth"] == 2
        assert rows["leaf"]["depth"] == 3
        assert rows["leaf"]["via"] == rows["mid"]["qualified_name"]

    def test_walk_ends_where_the_graph_does(self, repo):
        result = query_graph("callers_of", "leaf", repo, depth=5)

        assert set(_names(result)) == {"mid", "top", "root_fn"}
        assert result["depth"] == 5
        assert result["nodes_by_depth"] == {"1": 1, "2": 1, "3": 1}

    def test_nearer_hops_come_first(self, repo):
        result = query_graph("callers_of", "hub", repo, depth=2)

        depths = [row.get("depth", 1) for row in result["results"]]
        assert depths == sorted(depths)
        assert set(_names(result)) == {"f1", "f2", "f3", "g1", "g2"}

    def test_one_row_per_call_site_and_each_node_at_one_hop(self, repo):
        result = query_graph("callers_of", "hub", repo, depth=2)

        rows = [(row["name"], row.get("depth", 1)) for row in result["results"]]
        # g1 calls f1 and f2, g2 calls f2 and f3: one row per call site.
        assert Counter(rows) == Counter({
            ("f1", 1): 1, ("f2", 1): 1, ("f3", 1): 1, ("g1", 2): 2, ("g2", 2): 2,
        })
        assert result["distinct_nodes"] == 5
        assert result["nodes_by_depth"] == {"1": 3, "2": 2}

    def test_minimal_rows_keep_depth_and_via(self, repo):
        result = query_graph("callers_of", "leaf", repo, depth=2, detail_level="minimal")

        rows = _by_name(result)
        assert rows["top"]["depth"] == 2
        assert rows["top"]["via"].endswith("::mid")
        assert "depth" not in rows["mid"]
        assert result["depth"] == 2

    def test_mcp_tool_passes_depth(self, repo):
        result = asyncio.run(main.query_graph_tool(
            pattern="callers_of", target="leaf", repo_root=repo, depth=3,
        ))

        assert set(_names(result)) == {"mid", "top", "root_fn"}


class TestCycles:
    def test_mutual_recursion_ends(self, repo):
        result = query_graph("callers_of", "ping", repo, depth=5)

        names = _names(result)
        assert sorted(names) == ["pong", "start"]
        assert result["nodes_by_depth"] == {"1": 2}

    def test_callees_round_a_cycle_end(self, repo):
        result = query_graph("callees_of", "ping", repo, depth=5)

        assert _names(result) == ["pong"]

    def test_self_recursion_is_listed_once(self, repo):
        one = query_graph("callers_of", "fact", repo)
        deep = query_graph("callers_of", "fact", repo, depth=4)

        # One hop has always listed a recursive call; deeper hops add nothing.
        assert sorted(_names(one)) == ["fact", "use_fact"]
        assert sorted(_names(deep)) == ["fact", "use_fact"]
        assert all("depth" not in row for row in deep["results"])


class TestTheCap:
    def test_depth_past_the_cap_is_cut_and_said(self, repo):
        result = query_graph("callers_of", "d0", repo, depth=99)

        assert result["depth"] == query._MAX_CALL_DEPTH == 5
        assert result["depth_capped"] is True
        assert "capped at 5" in result["summary"]
        assert set(_names(result)) == {f"d{i}" for i in range(1, 6)}
        assert max(row.get("depth", 1) for row in result["results"]) == 5

    def test_at_the_cap_nothing_is_said(self, repo):
        result = query_graph("callers_of", "d0", repo, depth=5)

        assert "depth_capped" not in result

    def test_node_limit_stops_the_walk(self, repo, monkeypatch):
        monkeypatch.setattr(query, "_MAX_CALL_DEPTH_NODES", 1)

        result = query_graph("callers_of", "hub", repo, depth=3)

        assert result["depth_incomplete"] is True
        assert "stopped after 1 nodes" in result["summary"]
        # Hop one is always whole; only one of its nodes was walked further.
        assert {"f1", "f2", "f3"} <= set(_names(result))

    def test_rows_past_one_hop_are_capped(self, repo, monkeypatch):
        monkeypatch.setattr(query, "_MAX_CALL_DEPTH_RESULTS", 2)

        result = query_graph("callers_of", "hub", repo, depth=2, max_results=500)

        assert len(result["results"]) == 2
        assert result["result_count"] == 7
        assert result["results_omitted"] == 5
        # The nearest rows are the ones kept.
        assert all("depth" not in row for row in result["results"])

    def test_one_hop_is_not_held_to_the_depth_ceiling(self, repo, monkeypatch):
        monkeypatch.setattr(query, "_MAX_CALL_DEPTH_RESULTS", 1)

        result = query_graph("callers_of", "hub", repo)

        assert len(result["results"]) == 3


class TestValidation:
    @pytest.mark.parametrize("depth", [0, -1, True, 1.5, "2"])
    def test_bad_depth_is_refused(self, repo, depth):
        with pytest.raises(ValueError, match="depth"):
            query_graph("callers_of", "leaf", repo, depth=depth)

    @pytest.mark.parametrize("pattern", ["importers_of", "tests_for", "references_to"])
    def test_depth_on_another_pattern_is_an_error(self, repo, pattern):
        result = query_graph(pattern, "leaf", repo, depth=2)

        assert result["status"] == "error"
        assert "callers_of and callees_of" in result["error"]

    def test_depth_one_on_another_pattern_is_fine(self, repo):
        assert query_graph("children_of", "chain.py", repo, depth=1)["status"] == "ok"


class TestGuessedHops:
    """A row reached through a bare-name match is a guess, however it was called."""

    @pytest.fixture
    def guessed(self, tmp_path) -> str:
        root = tmp_path.resolve()
        (root / ".git").mkdir()

        def path(name: str) -> str:
            return (root / name).as_posix()

        store = GraphStore(get_db_path(root))
        try:
            for name, file in (("leaf", "a.py"), ("guess", "b.py"), ("outer", "c.py"),
                               ("bound", "d.py"), ("far", "e.py")):
                store.upsert_node(NodeInfo(
                    kind="Function", name=name, file_path=path(file),
                    line_start=1, line_end=5, language="python",
                ))
            # ``guess`` names leaf by its bare name only; the others are bound.
            for source, target, file, line in (
                (f"{path('b.py')}::guess", "leaf", "b.py", 2),
                (f"{path('c.py')}::outer", f"{path('b.py')}::guess", "c.py", 3),
                (f"{path('d.py')}::bound", f"{path('a.py')}::leaf", "d.py", 4),
                (f"{path('e.py')}::far", f"{path('d.py')}::bound", "e.py", 5),
            ):
                store.upsert_edge(EdgeInfo(
                    kind="CALLS", source=source, target=target,
                    file_path=path(file), line=line,
                ))
            store.commit()
        finally:
            store.close()
        return str(root)

    def test_a_guess_marks_every_row_past_it(self, guessed):
        result = query_graph("callers_of", "leaf", guessed, depth=2)

        rows = _by_name(result)
        assert rows["guess"]["target_resolution"] == "unresolved"
        # outer's own call is bound, but the hop before it was a guess.
        assert rows["outer"]["target_resolution"] == "unresolved"
        assert "target_resolution" not in rows["bound"]
        assert "target_resolution" not in rows["far"]
        assert result["resolution_split"] == {"direct": 2, "unresolved": 2}
        assert "2 of 4 call sites" in result["confidence"]

    def test_direct_does_not_walk_past_a_guess(self, guessed):
        result = query_graph("callers_of", "leaf", guessed, depth=2, resolution="direct")

        assert sorted(_names(result)) == ["bound", "far"]

    def test_unresolved_keeps_only_the_guessed_rows(self, guessed):
        result = query_graph("callers_of", "leaf", guessed, depth=2, resolution="unresolved")

        assert sorted(_names(result)) == ["guess", "outer"]
        assert result["nodes_by_depth"] == {"1": 1, "2": 1}


class TestCli:
    def test_cli_runs_depth(self, repo, capsys):
        argv = ["code-review-graph", "query", "callers_of", "leaf", "--depth", "3",
                "--repo", repo]
        with patch.object(sys, "argv", argv):
            cli.main()

        result = json.loads(capsys.readouterr().out)
        assert set(_names(result)) == {"mid", "top", "root_fn"}

    def test_cli_leaves_depth_out_unless_given(self, tmp_path, monkeypatch, capsys):
        root = tmp_path / "repo"
        root.mkdir()
        (root / ".git").mkdir()
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "graph.db").touch()
        monkeypatch.setenv("CRG_DATA_DIR", str(data_dir))
        for extra, expected in (([], None), (["--depth", "2"], 2)):
            argv = ["code-review-graph", "query", "callers_of", "x", *extra,
                    "--repo", str(root)]
            with patch.object(sys, "argv", argv):
                with patch(
                    "code_review_graph.tools.query_graph", return_value={"status": "ok"},
                ) as tool:
                    cli.main()
            assert tool.call_args.kwargs.get("depth") == expected

    @pytest.mark.parametrize("arguments", [
        ["query", "callers_of", "x", "--depth", "0"],
        ["query", "importers_of", "x", "--depth", "2"],
    ])
    def test_cli_refuses_bad_depth(self, arguments):
        with patch.object(sys, "argv", ["code-review-graph", *arguments]):
            with pytest.raises(SystemExit) as exc_info:
                cli.main()
        assert exc_info.value.code == 2


def test_long_chain_fixture_is_as_long_as_the_cap_needs():
    """The cap test needs a chain longer than the cap, or it proves nothing."""
    assert _CHAIN_LENGTH - 1 > query._MAX_CALL_DEPTH
