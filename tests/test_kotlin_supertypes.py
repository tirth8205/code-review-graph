"""Kotlin INHERITS edges name the supertypes of a class, and nothing else."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.refactor import find_dead_code
from code_review_graph.tools import query_graph


@pytest.mark.parametrize(
    ("declaration", "targets"),
    [
        ("class Child", []),
        ("interface Child", []),
        ("object Child", []),
        ("class Child : Iface", ["Iface"]),
        ("class Child(n: Int) : Base(n)", ["Base"]),
        ("class Child(n: Int) : Base(n), Iface", ["Base", "Iface"]),
        ("object Child : Base(1)", ["Base"]),
        ("enum class Child(val n: Int) : Iface { ONE(1) }", ["Iface"]),
        ("interface Child : Left, Right", ["Left", "Right"]),
        ("class Child(r: Repo) : Repo by r", ["Repo"]),
        ("class Child(r: Repo) : Repo by wrap(r), Iface", ["Repo", "Iface"]),
        ("class Child : Outer.Inner()", ["Outer.Inner"]),
        # Type arguments stay as written, as they do for Java and C#.
        ("class Child : Box<Int>()", ["Box<Int>"]),
        ("class Child : /* before */ Base(1) /* after */", ["Base"]),
    ],
)
def test_inherits_edges_name_only_the_supertypes(declaration, targets):
    _, edges = CodeParser().parse_bytes(
        Path("sample.kt"), f"package sample\n{declaration}\n".encode(),
    )
    inherits = [(edge.source, edge.target) for edge in edges if edge.kind == "INHERITS"]
    assert inherits == [("sample.kt::Child", target) for target in targets]


@pytest.fixture()
def kotlin_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    (tmp_path / ".git").mkdir()
    (tmp_path / "Shapes.kt").write_text(
        "package shapes\n\nopen class Shape(val sides: Int)\n\nclass Unused\n",
        encoding="utf-8",
    )
    (tmp_path / "Square.kt").write_text(
        "package shapes\n\nclass Square : Shape(4)\n", encoding="utf-8",
    )
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        full_build(tmp_path, store)
    return tmp_path


def test_inheritors_of_finds_the_subclass_and_not_the_class_itself(kotlin_repo):
    result = query_graph(
        pattern="inheritors_of", target="Shape", repo_root=str(kotlin_repo),
    )
    assert result["status"] == "ok"
    assert [item["name"] for item in result["results"]] == ["Square"]


def test_a_class_is_not_kept_alive_by_its_own_name(kotlin_repo):
    with GraphStore(kotlin_repo / ".code-review-graph" / "graph.db") as store:
        dead = {item["name"] for item in find_dead_code(store, kind="Class")}
    assert "Unused" in dead
    assert "Shape" not in dead
