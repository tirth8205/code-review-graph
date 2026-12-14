"""Graphs built before Java records were classes upgrade once.

PR #1247 indexes a Java record as a class, so its members move from
``Point.java::sum`` to ``Point.java::Point.sum``. A graph built before still
holds the old spelling. Re-parsing an importer whose bytes did not change keeps
its node rows and replaces only its edges, so without an upgrade those edges
would name nodes that do not exist.
"""

import json
from pathlib import Path

import pytest

from code_review_graph import parser as parser_module
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    JAVA_RECORD_IDENTITY_VERSION,
    full_build,
    incremental_update,
)

FILES = {
    "util/Svc.java": (
        "package util;\n"
        "public class Svc { public static int run(int v) { return v; } }\n"
    ),
    "app/Point.java": (
        "package app;\n"
        "import util.Svc;\n"
        "public record Point(int x, int y) implements Comparable<Point> {\n"
        "    public Point { validate(x); }\n"
        "    private static void validate(int v) { Svc.run(v); }\n"
        "    public int sum() { return Svc.run(x) + y; }\n"
        "    public int compareTo(Point o) { return sum() - o.sum(); }\n"
        "}\n"
    ),
    # A record with no members leaves no rows of its own in an old graph.
    "app/Tag.java": (
        "package app;\n"
        "import util.Svc;\n"
        "public record Tag(String name) implements java.io.Serializable {}\n"
    ),
    "other/Caller.java": (
        "package other;\n"
        "import app.Point;\n"
        "public class Caller { int go() { Point p = new Point(1, 2); return p.sum(); } }\n"
    ),
}


def _write(root: Path) -> None:
    for name, source in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


def _build_as_released(root: Path, store: GraphStore, monkeypatch) -> None:
    """Build the graph the way releases before #1247 did: records are not classes."""
    with monkeypatch.context() as patch:
        patch.setenv("CRG_SERIAL_PARSE", "1")
        patch.setitem(
            parser_module._CLASS_TYPES, "java",
            ["class_declaration", "interface_declaration", "enum_declaration"],
        )
        patch.setitem(
            parser_module._FUNCTION_TYPES, "java",
            ["method_declaration", "constructor_declaration"],
        )
        full_build(root, store)
    store._conn.execute("DELETE FROM metadata WHERE key = 'java_record_identity_version'")
    store._conn.commit()


def _dangling(store: GraphStore, root: Path) -> list[tuple[str, str]]:
    nodes = {row[0] for row in store._conn.execute("SELECT qualified_name FROM nodes")}
    prefix = f"{root.as_posix()}/"
    return sorted(
        (kind, name.replace(prefix, ""))
        for kind, source, target in store._conn.execute(
            "SELECT kind, source_qualified, target_qualified FROM edges",
        )
        for name in (source, target)
        if name.startswith(prefix) and "::" in name and name not in nodes
    )


@pytest.fixture
def released(tmp_path, monkeypatch):
    _write(tmp_path)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        _build_as_released(tmp_path, store, monkeypatch)
        point = (tmp_path / "app/Point.java").as_posix()
        assert store.get_node(f"{point}::sum") is not None
        assert store.get_node(f"{point}::Point") is None
        assert _dangling(store, tmp_path) == []
        yield tmp_path, store


def test_editing_a_file_a_record_imports_leaves_no_dangling_edges(released):
    root, store = released
    # Editing the callee re-parses Point.java and Tag.java as importers with
    # unchanged bytes; their records must not keep the old rows.
    svc = root / "util/Svc.java"
    svc.write_text(svc.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8")
    incremental_update(root, store, changed_files=["util/Svc.java"])

    assert _dangling(store, root) == []
    point = (root / "app/Point.java").as_posix()
    assert store.get_node(f"{point}::Point") is not None
    assert store.get_node(f"{point}::Point.sum") is not None
    assert store.get_node(f"{point}::sum") is None
    assert store.get_node(f"{(root / 'app/Tag.java').as_posix()}::Tag") is not None
    assert store.get_metadata("java_record_identity_version") == JAVA_RECORD_IDENTITY_VERSION
    assert json.loads(store.get_metadata("nested_scope_identity_pending_files")) == []

    # The upgrade is one-shot.
    again = incremental_update(root, store, changed_files=[])
    assert again["files_updated"] == 0


def test_upgrade_with_no_changes_resolves_callers_of_record_members(released):
    root, store = released
    caller = f"{(root / 'other/Caller.java').as_posix()}::Caller.go"
    point_sum = f"{(root / 'app/Point.java').as_posix()}::Point.sum"

    incremental_update(root, store, changed_files=[])

    # Caller.java's bytes did not change, but its call now has a record to land on.
    assert caller in {e.source_qualified for e in store.get_edges_by_target(point_sum)}
    assert _dangling(store, root) == []


def test_java_graph_without_records_records_the_version_without_reparsing(
    tmp_path, monkeypatch,
):
    (tmp_path / "Svc.java").write_text(FILES["util/Svc.java"], encoding="utf-8")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        _build_as_released(tmp_path, store, monkeypatch)
        result = incremental_update(tmp_path, store, changed_files=[])
        assert result["files_updated"] == 0
        version = store.get_metadata("java_record_identity_version")
        assert version == JAVA_RECORD_IDENTITY_VERSION


def test_full_build_records_the_version(tmp_path):
    _write(tmp_path)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        version = store.get_metadata("java_record_identity_version")
        assert version == JAVA_RECORD_IDENTITY_VERSION
        result = incremental_update(tmp_path, store, changed_files=[])
        assert result["files_updated"] == 0
