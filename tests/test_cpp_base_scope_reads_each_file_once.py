"""One query reads each C++ file's scope facts once, however many bases it checks.

Checking a qualified C++ base needs the declarations and ``using namespace``
directives every other C++ file shows. ``inheritors_of``, ``path_to`` and the
exports read all C++ File rows again for each file that holds a derived class,
and looked through every class of the base's first written namespace for each
base, so a repository of a thousand C++ files took seconds where it took
milliseconds before. Now one ``CppBaseScopes`` per query reads each only once.

Pins the review fix to PR #1254 (qualified and templated C++ bases, #1252).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph import graph as graph_module
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.tools import query as query_module
from code_review_graph.tools.query import query_graph
from code_review_graph.visualization import export_graph_data

MODULES = 8
READ_ALL_FILES = "FROM nodes WHERE kind = 'File' AND language = 'cpp'"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A cold C++ grammar load can take longer than the default probe timeout.
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    (tmp_path / "base.hpp").write_text(
        "namespace proj { namespace core { class Base {}; } }\n", encoding="utf-8",
    )
    for index in range(MODULES):
        (tmp_path / f"mod{index}.hpp").write_text(
            '#include "base.hpp"\n'
            f"namespace proj {{ namespace mod{index} {{\n"
            f"typedef int Int{index};\n"
            f"class Peer{index} {{}};\n"
            f"class Derived{index} : public core::Base {{}};\n"
            "} }\n",
            encoding="utf-8",
        )
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
    return tmp_path


def _trace(store: GraphStore, statements: list[str]) -> None:
    store._conn.set_trace_callback(statements.append)


def test_inheritors_of_reads_every_cpp_file_once(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements: list[str] = []
    open_store = query_module._get_store

    def traced_store(*args, **kwargs):
        store, root = open_store(*args, **kwargs)
        _trace(store, statements)
        return store, root

    monkeypatch.setattr(query_module, "_get_store", traced_store)
    result = query_graph("inheritors_of", f"{repo / 'base.hpp'}::Base", repo_root=str(repo))

    assert result["status"] == "ok"
    assert sorted(child["name"] for child in result["results"]) == [
        f"Derived{index}" for index in range(MODULES)
    ]
    assert sum(READ_ALL_FILES in sql for sql in statements) == 1


def test_export_reads_every_cpp_file_once(repo: Path) -> None:
    statements: list[str] = []
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        _trace(store, statements)
        data = export_graph_data(store)

    inherits = sorted(
        edge["source"].rpartition("::")[2]
        for edge in data["edges"]
        if edge["kind"] == "INHERITS"
    )
    assert inherits == [f"Derived{index}" for index in range(MODULES)]
    assert sum(READ_ALL_FILES in sql for sql in statements) == 1


def test_classes_declaring_a_name_are_read_once_per_name(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    names: list[str] = []
    declaring = GraphStore.get_cpp_classes_declaring

    def counted(self: GraphStore, name: str):
        names.append(name)
        return declaring(self, name)

    monkeypatch.setattr(GraphStore, "get_cpp_classes_declaring", counted)
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        export_graph_data(store)

    assert names == ["core"]


def test_one_file_answer_matches_the_shared_reader(repo: Path) -> None:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        scopes = graph_module.CppBaseScopes(store)
        for index in range(MODULES):
            path = str(repo / f"mod{index}.hpp")
            assert store.get_cpp_base_scope_facts(path) == scopes.facts(path).lists()
