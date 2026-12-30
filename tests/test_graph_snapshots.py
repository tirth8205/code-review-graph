"""Saving a graph snapshot, reading it back and comparing two of them.

Every added and removed row is named, so a comparison that loses one fails.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from code_review_graph.communities import store_communities
from code_review_graph.graph import GraphStore
from code_review_graph.graph_diff import (
    diff_snapshots,
    load_snapshot,
    save_snapshot,
    take_snapshot,
)
from code_review_graph.parser import EdgeInfo, NodeInfo


@pytest.fixture
def store(tmp_path: Path) -> Iterator[GraphStore]:
    """``app.py`` holds ``read`` and ``write``; ``read`` calls ``write``."""
    with GraphStore(tmp_path / "graph.db") as graph:
        _put(graph, "app.py", ["read", "write"], ["read -> write"])
        _group(graph, files=["app.py::read", "app.py::write"])
        yield graph


def _put(store: GraphStore, path: str, names: list[str], calls: list[str]) -> None:
    """Replace what the graph holds for one file."""
    nodes = [NodeInfo(
        kind="File", name=path, file_path=path, line_start=1, line_end=9, language="python",
    )]
    nodes += [
        NodeInfo(
            kind="Function", name=name, file_path=path, line_start=1, line_end=2,
            language="python",
        )
        for name in names
    ]
    pairs = [pair.split(" -> ") for pair in calls]
    edges = [
        EdgeInfo(
            kind="CALLS", source=f"{path}::{source}", target=f"{path}::{target}",
            file_path=path, line=2,
        )
        for source, target in pairs
    ]
    store.store_file_nodes_edges(path, nodes, edges)


def _group(store: GraphStore, **members: list[str]) -> None:
    store_communities(store, [
        {"name": name, "size": len(names), "members": names} for name, names in members.items()
    ])


def test_a_snapshot_holds_every_node_edge_and_community(store: GraphStore) -> None:
    assert take_snapshot(store) == {
        "node_count": 3,
        "edge_count": 1,
        "nodes": {
            "app.py": {"kind": "File", "file": "app.py", "community_id": None},
            "app.py::read": {"kind": "Function", "file": "app.py", "community_id": 1},
            "app.py::write": {"kind": "Function", "file": "app.py", "community_id": 1},
        },
        "edges": {"app.py::read->app.py::write:CALLS"},
    }


def test_a_saved_snapshot_loads_back_the_same(store: GraphStore, tmp_path: Path) -> None:
    snapshot = take_snapshot(store)
    path = tmp_path / "before.json"

    save_snapshot(snapshot, path)

    assert load_snapshot(path) == snapshot
    # The one in hand is still a set, as saving must not change it.
    assert snapshot["edges"] == {"app.py::read->app.py::write:CALLS"}


def test_the_saved_file_lists_edges_in_order(store: GraphStore, tmp_path: Path) -> None:
    _put(store, "db.py", ["a", "b", "c"], ["c -> a", "b -> a", "a -> b"])
    path = tmp_path / "before.json"

    save_snapshot(take_snapshot(store), path)

    assert json.loads(path.read_text(encoding="utf-8"))["edges"] == [
        "app.py::read->app.py::write:CALLS",
        "db.py::a->db.py::b:CALLS",
        "db.py::b->db.py::a:CALLS",
        "db.py::c->db.py::a:CALLS",
    ]


def test_names_outside_ascii_survive_the_file(store: GraphStore, tmp_path: Path) -> None:
    _put(store, "café.py", ["größe"], [])
    path = tmp_path / "before.json"

    save_snapshot(take_snapshot(store), path)

    assert load_snapshot(path)["nodes"]["café.py::größe"] == {
        "kind": "Function", "file": "café.py", "community_id": None,
    }


def test_a_comparison_names_every_added_and_removed_row(
    store: GraphStore, tmp_path: Path,
) -> None:
    path = tmp_path / "before.json"
    save_snapshot(take_snapshot(store), path)

    # ``write`` becomes ``save``, and a second file arrives.
    _put(store, "app.py", ["read", "save"], ["read -> save"])
    _put(store, "log.py", ["note"], ["note -> note"])

    assert diff_snapshots(load_snapshot(path), take_snapshot(store)) == {
        "new_nodes": [
            {
                "qualified_name": "app.py::save", "kind": "Function", "file": "app.py",
                "community_id": None,
            },
            {
                "qualified_name": "log.py", "kind": "File", "file": "log.py",
                "community_id": None,
            },
            {
                "qualified_name": "log.py::note", "kind": "Function", "file": "log.py",
                "community_id": None,
            },
        ],
        "removed_nodes": ["app.py::write"],
        "new_edges": [
            "app.py::read->app.py::save:CALLS",
            "log.py::note->log.py::note:CALLS",
        ],
        "removed_edges": ["app.py::read->app.py::write:CALLS"],
        # ``read`` was stored again, so it is in no community until the next grouping.
        "community_changes": [
            {"node": "app.py::read", "before_community": 1, "after_community": None},
        ],
        "summary": {
            "nodes_added": 3,
            "nodes_removed": 1,
            "edges_added": 2,
            "edges_removed": 1,
            "community_moves": 1,
            "before_total": 3,
            "after_total": 5,
        },
    }


def test_the_same_graph_twice_has_no_differences(store: GraphStore) -> None:
    assert diff_snapshots(take_snapshot(store), take_snapshot(store)) == {
        "new_nodes": [],
        "removed_nodes": [],
        "new_edges": [],
        "removed_edges": [],
        "community_changes": [],
        "summary": {
            "nodes_added": 0,
            "nodes_removed": 0,
            "edges_added": 0,
            "edges_removed": 0,
            "community_moves": 0,
            "before_total": 3,
            "after_total": 3,
        },
    }


def test_a_node_that_changes_community_is_a_move(store: GraphStore) -> None:
    before = take_snapshot(store)

    _group(store, readers=["app.py::read"], writers=["app.py::write"])

    answer = diff_snapshots(before, take_snapshot(store))
    # A new grouping carries on from the last id, 1.
    assert sorted(answer["community_changes"], key=lambda move: move["node"]) == [
        {"node": "app.py::read", "before_community": 1, "after_community": 2},
        {"node": "app.py::write", "before_community": 1, "after_community": 3},
    ]
    assert answer["summary"]["community_moves"] == 2
    assert (answer["new_nodes"], answer["removed_nodes"]) == ([], [])


@pytest.mark.xfail(
    strict=True,
    reason="communities get new ids each time they are worked out and a move is judged by id, "
    "so grouping the same code the same way again counts every node as moved",
)
def test_the_same_grouping_again_is_not_a_move(store: GraphStore) -> None:
    before = take_snapshot(store)

    _group(store, files=["app.py::read", "app.py::write"])

    assert diff_snapshots(before, take_snapshot(store))["community_changes"] == []


def _many(count: int, community: int) -> dict:
    names = [f"app.py::f{number:03}" for number in range(count)]
    return {
        "node_count": count,
        "nodes": {
            name: {"kind": "Function", "file": "app.py", "community_id": community}
            for name in names
        },
        "edges": {f"{name}->{name}:CALLS" for name in names},
    }


def test_long_lists_are_cut_but_the_counts_are_not() -> None:
    empty: dict = {"nodes": {}, "edges": set()}
    many = _many(150, community=1)

    added, removed = diff_snapshots(empty, many), diff_snapshots(many, empty)

    first_100 = [f"app.py::f{number:03}" for number in range(100)]
    assert [node["qualified_name"] for node in added["new_nodes"]] == first_100
    assert added["new_edges"] == [f"{name}->{name}:CALLS" for name in first_100]
    assert removed["removed_nodes"] == first_100
    assert removed["removed_edges"] == [f"{name}->{name}:CALLS" for name in first_100]
    assert added["summary"] == {
        "nodes_added": 150, "nodes_removed": 0, "edges_added": 150, "edges_removed": 0,
        "community_moves": 0, "before_total": 0, "after_total": 150,
    }
    moved = diff_snapshots(many, _many(150, community=2))
    assert (len(moved["community_changes"]), moved["summary"]["community_moves"]) == (50, 150)


@pytest.mark.xfail(
    strict=True,
    reason="community moves are listed in the order of a set, so two runs give another order "
    "and, past 50 moves, other rows",
)
def test_community_moves_are_listed_in_order() -> None:
    changes = diff_snapshots(_many(150, community=1), _many(150, community=2))["community_changes"]

    assert [change["node"] for change in changes] == [f"app.py::f{n:03}" for n in range(50)]
