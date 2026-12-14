"""A qualified C++ base links only to a class its written scope can name.

``class B : public lib::util::Plain`` stores the leaf ``Plain`` as its
``INHERITS`` target, the same way an unqualified base is stored. The scope it
was written under is kept on the edge, and each C++ class records the
namespace it is declared in, so ``inheritors_of`` and ``path_to`` do not tie
``ext::Plain`` or ``testing::Test`` to the repository's own ``mine::Plain`` or
``mine::Test`` just because the leaf names match. A false negative is better
than a confident false positive (#943).

Pins PR #1254, which added ``INHERITS`` edges for qualified and templated C++
bases (#1252).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.tools.query import query_graph

MINE = b"""namespace mine {
class Plain { public: void ping(); };
class Test { public: virtual void SetUp(); };
}
namespace lib { namespace util { class Base {}; } }
namespace outer { template <class T> class Mid { public: class Inner {}; }; }
class GlobalBase {};
"""

USERS = b"""#include "mine.hpp"
class FromOtherPlain : public ext::Plain {};
class FromGtest : public testing::Test {};
class FromMinePlain : public mine::Plain {};
class FromRootPlain : public ::Plain {};
class FromLib : public lib::util::Base {};
namespace lib { class FromRelative : public util::Base {}; }
class FromNested : public outer::Mid<int>::Inner {};
class FromGlobal : public ::GlobalBase {};
class FromUnqualified : public GlobalBase {};
"""


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A cold C++ grammar load can take longer than the default probe timeout.
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    (tmp_path / "mine.hpp").write_bytes(MINE)
    (tmp_path / "users.cpp").write_bytes(USERS)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
    return tmp_path


def _inheritors(repo: Path, target: str) -> set[str]:
    result = query_graph(pattern="inheritors_of", target=target, repo_root=str(repo))
    assert result["status"] == "ok", result
    return {item["name"] for item in result["results"]}


def test_qualified_base_keeps_its_written_scope_on_the_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    _, edges = CodeParser().parse_bytes(Path("users.cpp"), USERS)
    scopes = {
        edge.source.rpartition("::")[2]: (edge.target, edge.extra.get("cpp_base_scope"))
        for edge in edges
        if edge.kind == "INHERITS"
    }
    assert scopes["FromOtherPlain"] == ("Plain", "ext")
    assert scopes["FromLib"] == ("Base", "lib::util")
    assert scopes["FromNested"] == ("Inner", "outer::Mid")
    assert scopes["FromRootPlain"] == ("Plain", "::")
    assert scopes["FromGlobal"] == ("GlobalBase", "::")
    assert scopes["FromUnqualified"] == ("GlobalBase", None)


def test_cpp_class_records_the_namespace_it_is_declared_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    nodes, _ = CodeParser().parse_bytes(Path("mine.hpp"), MINE)
    namespaces = {
        node.name: node.extra.get("cpp_namespace") for node in nodes if node.kind == "Class"
    }
    assert namespaces["Plain"] == "mine"
    assert namespaces["Base"] == "lib.util"
    assert namespaces["Inner"] == "outer"
    assert namespaces["GlobalBase"] is None


def test_base_from_another_namespace_is_not_an_inheritor(repo: Path) -> None:
    assert _inheritors(repo, "Plain") == {"FromMinePlain"}
    assert _inheritors(repo, "Test") == set()


def test_base_written_under_its_own_scope_is_an_inheritor(repo: Path) -> None:
    assert _inheritors(repo, "Base") == {"FromLib", "FromRelative"}
    assert _inheritors(repo, "Inner") == {"FromNested"}
    assert _inheritors(repo, "GlobalBase") == {"FromGlobal", "FromUnqualified"}


def test_path_does_not_guess_through_a_base_from_another_namespace(repo: Path) -> None:
    result = query_graph(
        pattern="path_to", target="FromGtest", to="Test", repo_root=str(repo),
    )
    assert result["status"] == "ok", result
    assert result["result_count"] == 0, result
