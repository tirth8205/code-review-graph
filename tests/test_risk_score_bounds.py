"""The risk score adds the right callers and never leaves 0 to 1.

Found by changing the score one line at a time and seeing no test fail; there
is no public issue number.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from code_review_graph.changes import compute_risk_score, risk_signals
from code_review_graph.graph import GraphNode, GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo

_FILE = "app.py"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[GraphStore]:
    with GraphStore(tmp_path / "graph.db") as opened:
        yield opened


def _add(store: GraphStore, name: str, community: int | None) -> GraphNode:
    store.upsert_node(NodeInfo(
        kind="Function", name=name, file_path=_FILE,
        line_start=1, line_end=2, language="python",
    ))
    store._conn.execute("UPDATE nodes SET community_id = ? WHERE name = ?", (community, name))
    store.commit()
    node = store.get_node(f"{_FILE}::{name}")
    assert node is not None
    return node


def _call(store: GraphStore, caller: GraphNode, callee: GraphNode) -> None:
    store.upsert_edge(EdgeInfo(
        kind="CALLS", source=caller.qualified_name, target=callee.qualified_name,
        file_path=_FILE, line=1,
    ))
    store.commit()


def test_a_caller_in_no_community_did_not_cross_one(store: GraphStore) -> None:
    node = _add(store, "target", 1)
    for name, community in (("nowhere", None), ("inside", 1), ("outside", 2)):
        _call(store, _add(store, name, community), node)

    signals = risk_signals(store, node)

    assert signals["cross_community"] == {"score": 0.05, "count": 1}
    assert signals["callers"] == {"score": 0.1, "count": 3}


def test_the_score_stops_at_one(store: GraphStore) -> None:
    """Every signal at its highest adds up to 1.15."""
    node = _add(store, "check_password", 1)
    for index in range(3):
        _call(store, _add(store, f"caller_{index}", 2), node)
    store._conn.execute(
        "INSERT INTO flows (name, entry_point_id, depth, node_count, file_count,"
        " criticality, path_json) VALUES ('login', ?, 1, 1, 1, 0.9, '[]')",
        (node.id,),
    )
    store._conn.execute(
        "INSERT INTO flow_memberships (flow_id, node_id, position)"
        " SELECT id, ?, 0 FROM flows",
        (node.id,),
    )
    store.commit()
    churn = {_FILE: 10}

    scores = {name: signal["score"] for name, signal in risk_signals(store, node, churn).items()}
    assert scores == {
        "flows": 0.25,
        "cross_community": pytest.approx(0.15),
        "tests": 0.30,
        "security": 0.20,
        "callers": 0.10,
        "churn": 0.15,
    }
    assert sum(scores.values()) == pytest.approx(1.15)
    assert compute_risk_score(store, node, churn) == 1.0
