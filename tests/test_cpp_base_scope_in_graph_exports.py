"""The graph view and exports link a qualified C++ base only where its scope can.

``class Other : public ext::Plain`` stores the leaf ``Plain`` as its
``INHERITS`` target and keeps ``ext`` on the edge. ``export_graph_data``, which
the HTML view, the file exports and the path view all read, matched that leaf
by name alone and drew ``Other`` as a subclass of the repository's
``mine::Plain``. It must apply the same scope rule as ``inheritors_of``, and a
seeded view must still match a full read byte for byte.

Pins the review fixes to PR #1254 (qualified and templated C++ bases, #1252).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.neighbourhood import NeighbourhoodSpec, extract
from code_review_graph.visualization import export_graph_data

MINE = b"""namespace mine {
class Plain {};
class Test {};
}
"""

USERS = b"""#include "mine.hpp"
class Uses : public mine::Plain {};
namespace mine { class Near : public Plain {}; }
class Other : public ext::Plain {};
class FooTest : public testing::Test {};
"""


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # A cold C++ grammar load can take longer than the default probe timeout.
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    (tmp_path / "mine.hpp").write_bytes(MINE)
    (tmp_path / "users.cpp").write_bytes(USERS)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as graph:
        assert full_build(tmp_path, graph)["errors"] == []
        yield graph


def _inherits(data: dict) -> set[tuple[str, str]]:
    return {
        (edge["source"].rpartition("::")[2], edge["target"].rpartition("/")[2])
        for edge in data["edges"]
        if edge["kind"] == "INHERITS"
    }


def test_full_export_drops_a_base_from_another_namespace(store: GraphStore) -> None:
    assert _inherits(export_graph_data(store)) == {
        ("Uses", "mine.hpp::Plain"),
        ("Near", "mine.hpp::Plain"),
    }


def test_seeded_view_matches_the_full_read(store: GraphStore) -> None:
    seeded = export_graph_data(store, seed_symbols=["Plain"])
    spec = NeighbourhoodSpec.from_args(seed_symbols=["Plain"]).validate()
    assert json.dumps(seeded) == json.dumps(extract(export_graph_data(store), spec))
    assert ("Other", "mine.hpp::Plain") not in _inherits(seeded)


def test_path_view_finds_no_route_through_another_namespace(store: GraphStore) -> None:
    data = export_graph_data(store, path_from="FooTest", path_to="Test")
    assert data["neighbourhood"]["path"] == []
