"""The exact nodes ``traverse_graph`` walks and the exact rows ``find_large_functions`` lists.

The graphs are drawn by hand, so each answer can be checked on paper.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.search import rebuild_fts_index
from code_review_graph.tools import find_large_functions, traverse_graph_func


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def store(repo: Path) -> Iterator[GraphStore]:
    with GraphStore(get_db_path(repo)) as graph:
        yield graph


def _functions(store: GraphStore, *names: str) -> None:
    for name in names:
        store.upsert_node(NodeInfo(
            kind="Function", name=name, file_path="app.py", line_start=1, line_end=2,
            language="python",
        ))


def _calls(store: GraphStore, *pairs: str) -> None:
    for line, pair in enumerate(pairs, start=1):
        source, target = (f"app.py::{name}" for name in pair.split(" -> "))
        store.upsert_edge(EdgeInfo(
            kind="CALLS", source=source, target=target, file_path="app.py", line=line,
        ))
    rebuild_fts_index(store)
    store.commit()


# --- traverse_graph ----------------------------------------------------------


@pytest.fixture
def chain(repo: Path, store: GraphStore) -> str:
    """alpha -> bravo -> charlie -> delta -> foxtrot, and echo -> bravo."""
    _functions(store, "alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf")
    _calls(
        store, "alpha -> bravo", "bravo -> charlie", "charlie -> delta",
        "delta -> foxtrot", "echo -> bravo",
    )
    return str(repo)


def _walk(root: str, query: str, **options) -> list[tuple[str, int]]:
    answer = traverse_graph_func(query, repo_root=root, **options)
    assert answer["nodes_visited"] == len(answer["traversal"])
    return [(row["name"], row["depth"]) for row in answer["traversal"]]


def test_depth_one_is_the_callees_then_the_callers(chain: str) -> None:
    assert _walk(chain, "bravo", depth=1) == [
        ("bravo", 0), ("charlie", 1), ("alpha", 1), ("echo", 1),
    ]


def test_depth_two_adds_only_the_next_hop(chain: str) -> None:
    assert _walk(chain, "bravo", depth=2) == [
        ("bravo", 0), ("charlie", 1), ("alpha", 1), ("echo", 1), ("delta", 2),
    ]


def test_the_walk_goes_up_through_callers_too(chain: str) -> None:
    """``foxtrot`` calls nothing, so every step from it goes against an arrow."""
    assert _walk(chain, "foxtrot", depth=2) == [("foxtrot", 0), ("delta", 1), ("charlie", 2)]


def test_a_node_with_no_links_is_the_whole_answer(chain: str) -> None:
    assert _walk(chain, "golf", depth=6) == [("golf", 0)]


def test_a_cycle_is_walked_once_around(repo: Path, store: GraphStore) -> None:
    _functions(store, "alpha", "bravo", "charlie", "delta")
    _calls(
        store, "alpha -> bravo", "bravo -> charlie", "charlie -> delta", "delta -> alpha",
        "alpha -> alpha",
    )

    # ``delta`` is one hop back, not three hops on.
    assert _walk(str(repo), "alpha", depth=6) == [
        ("alpha", 0), ("bravo", 1), ("delta", 1), ("charlie", 2),
    ]


def test_depth_first_follows_one_branch_to_its_end(chain: str) -> None:
    walked = _walk(chain, "alpha", mode="dfs", depth=6)

    # The last neighbour queued is taken first: up to ``echo``, then down.
    assert walked == [
        ("alpha", 0), ("bravo", 1), ("echo", 2), ("charlie", 2), ("delta", 3), ("foxtrot", 4),
    ]


def test_a_row_and_its_answer_name_the_start_and_the_limits(chain: str) -> None:
    answer = traverse_graph_func("alpha", depth=1, token_budget=500, repo_root=chain)

    assert answer["traversal"][0] == {
        "name": "alpha", "qualified_name": "app.py::alpha", "kind": "Function",
        "file": "app.py", "depth": 0,
    }
    del answer["traversal"], answer["next_tool_suggestions"]
    assert answer == {
        "start_node": "app.py::alpha",
        "mode": "bfs",
        "max_depth": 1,
        "token_budget": 500,
        "nodes_visited": 2,
        "truncated": False,
    }


def test_the_walk_stops_when_the_budget_runs_out_and_says_so(chain: str) -> None:
    """The cut falls exactly where the rows' own size reaches the budget."""
    rows = traverse_graph_func("bravo", depth=2, repo_root=chain)["traversal"]
    sizes = [len(str(row)) // 4 for row in rows]

    two = traverse_graph_func("bravo", depth=2, token_budget=sum(sizes[:2]), repo_root=chain)
    assert (two["traversal"], two["truncated"]) == (rows[:2], True)

    none = traverse_graph_func("bravo", depth=2, token_budget=1, repo_root=chain)
    assert (none["traversal"], none["nodes_visited"], none["truncated"]) == ([], 0, True)

    every = traverse_graph_func("bravo", depth=2, token_budget=sum(sizes), repo_root=chain)
    assert (every["traversal"], every["truncated"]) == (rows, False)


def test_depth_is_held_between_one_and_six(repo: Path, store: GraphStore) -> None:
    names = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
    _functions(store, *names)
    _calls(store, *(f"{a} -> {b}" for a, b in zip(names, names[1:])))

    deep = traverse_graph_func("alpha", depth=99, repo_root=str(repo))
    assert (deep["max_depth"], [row["name"] for row in deep["traversal"]]) == (6, names[:7])

    shallow = traverse_graph_func("alpha", depth=0, repo_root=str(repo))
    assert (shallow["max_depth"], [row["name"] for row in shallow["traversal"]]) == (
        1, names[:2],
    )


def test_a_start_that_matches_nothing_is_an_error(chain: str) -> None:
    assert traverse_graph_func("zebra", repo_root=chain) == {
        "error": "No node matching 'zebra'", "nodes": [],
    }


# --- find_large_functions ----------------------------------------------------


def _sized(store: GraphStore, path: str, name: str, lines: int, kind: str = "Function") -> None:
    store.upsert_node(NodeInfo(
        kind=kind, name=name, file_path=path, line_start=11, line_end=10 + lines,
        language="python", is_test=kind == "Test",
    ))


@pytest.fixture
def sized(repo: Path, store: GraphStore) -> str:
    big, small = f"{repo}/pkg/big.py", f"{repo}/pkg/small.py"
    # The filter reads the whole path, so this folder has a name no temporary folder has.
    checks = f"{repo}/unit-checks/test_big.py"
    _sized(store, big, big, 300, kind="File")
    _sized(store, small, "at_the_limit", 50)
    _sized(store, small, "one_short", 49)
    _sized(store, big, "huge", 120)
    _sized(store, big, "Widget", 90, kind="Class")
    _sized(store, checks, "test_huge", 80, kind="Test")
    store.commit()
    return str(repo)


def _found(root: str, **options) -> list[tuple[str, int]]:
    answer = find_large_functions(repo_root=root, **options)
    return [(Path(row["name"]).name, row["line_count"]) for row in answer["results"]]


def test_rows_are_largest_first_and_the_limit_counts_as_large(sized: str) -> None:
    assert _found(sized, min_lines=50) == [
        ("big.py", 300), ("huge", 120), ("Widget", 90), ("test_huge", 80), ("at_the_limit", 50),
    ]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"kind": "Function"}, [("huge", 120), ("at_the_limit", 50)]),
        ({"kind": "Class"}, [("Widget", 90)]),
        ({"kind": "Test"}, [("test_huge", 80)]),
        ({"kind": "File"}, [("big.py", 300)]),
        ({"file_path_pattern": "small"}, [("at_the_limit", 50)]),
        ({"file_path_pattern": "unit-checks/"}, [("test_huge", 80)]),
        ({"file_path_pattern": "small", "kind": "Class"}, []),
        (
            {"min_lines": 49, "file_path_pattern": "small"},
            [("at_the_limit", 50), ("one_short", 49)],
        ),
        ({"min_lines": 121}, [("big.py", 300)]),
    ],
)
def test_each_filter_keeps_only_its_own_rows(sized: str, options: dict, expected: list) -> None:
    assert _found(sized, **options) == expected


def test_the_limit_cuts_the_list_but_not_the_count(sized: str) -> None:
    answer = find_large_functions(repo_root=sized, limit=2)

    assert [row["line_count"] for row in answer["results"]] == [300, 120]
    assert {
        key: answer[key] for key in
        ("status", "total", "total_found", "result_count", "results_omitted", "truncated")
    } == {
        "status": "ok", "total": 5, "total_found": 5, "result_count": 5,
        "results_omitted": 3, "truncated": True,
    }


def test_the_summary_lists_each_row_with_its_place(sized: str) -> None:
    answer = find_large_functions(
        repo_root=sized, kind="Function", file_path_pattern="pkg", detail_level="minimal",
    )

    assert answer["summary"].splitlines() == [
        "Found 2 node(s) with >= 50 lines (kind=Function) matching 'pkg':",
        "   120 lines | Function | huge (pkg/big.py:11)",
        "    50 lines | Function | at_the_limit (pkg/small.py:11)",
    ]
    assert answer["results"] == [
        {
            "name": "huge", "kind": "Function", "relative_path": "pkg/big.py",
            "line_start": 11, "line_count": 120,
        },
        {
            "name": "at_the_limit", "kind": "Function", "relative_path": "pkg/small.py",
            "line_start": 11, "line_count": 50,
        },
    ]
    assert (answer["total"], answer["results_omitted"], answer["truncated"]) == (2, 0, False)


def test_nothing_large_is_an_empty_answer_not_an_error(sized: str) -> None:
    answer = find_large_functions(repo_root=sized, min_lines=1000)

    assert (answer["status"], answer["results"], answer["total"]) == ("ok", [], 0)
    assert answer["summary"] == "Found 0 node(s) with >= 1000 lines:"


@pytest.mark.xfail(
    strict=True,
    reason="the path filter goes into a SQL LIKE as it is, so an underscore matches any letter",
)
def test_an_underscore_in_the_path_filter_is_an_underscore(repo: Path, store: GraphStore) -> None:
    _sized(store, f"{repo}/my_app.py", "right", 60)
    _sized(store, f"{repo}/my-app.py", "wrong", 70)
    store.commit()

    assert _found(str(repo), file_path_pattern="my_app") == [("right", 60)]


@pytest.mark.xfail(
    strict=True,
    reason="the path filter reads the whole path on disk, so a filter that matches a folder "
    "above the repository keeps every row",
)
def test_the_path_filter_reads_the_path_inside_the_repository(tmp_path: Path) -> None:
    root = tmp_path / "src" / "shop"
    (root / ".git").mkdir(parents=True)
    with GraphStore(get_db_path(root)) as store:
        _sized(store, f"{root}/src/app.py", "right", 60)
        _sized(store, f"{root}/docs/conf.py", "wrong", 70)
        store.commit()

    assert _found(str(root), file_path_pattern="src/") == [("right", 60)]
