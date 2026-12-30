"""A qualified C++ base is checked against every class around both ends.

A C++ class records only its innermost class as ``parent_name``, so
``app::Server::Conn::Listener`` looked like ``app::Conn::Listener``, and
``Conn::Listener`` written inside ``namespace app`` (where ``Conn`` is
``ext::Conn``) linked to it with no caveat. The derived class lost its outer
classes the same way. A class inside an enclosing class that has no plain name
(``struct Server::Conn``, an anonymous struct), inside a union or inside a
function looked like a namespace member too.

Each C++ class now records the whole chain of classes around it. When a class
in that chain cannot be named, the scope is unknown and a qualified base gives
no link. A function-local class can never be named by a qualified base,
though its own qualified base is still looked up from the scopes around it.

Pins the review fixes to PR #1254 (qualified and templated C++ bases, #1252).
A false negative is better than a confident false positive (#943).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.tools.query import query_graph
from code_review_graph.visualization import export_graph_data

SERVER = b"""namespace app {
struct Server {
  struct Conn { struct Listener {}; };
  struct Near : Conn::Listener {};
};
}
"""

USERS = b"""#include "server.hpp"
struct Far : app::Server::Conn::Listener {};
namespace app {
using ext::Conn;
struct Wrong : Conn::Listener {};
struct Other { struct Server { struct AlsoWrong : Conn::Listener {}; }; };
}
"""

ODD = b"""namespace app {
struct Hub { struct Port; };
struct Hub::Port { struct OutOfLine {}; };
union U { struct InUnion {}; };
void run() { struct InFunction {}; }
void use() { struct E : U::InUnion {}; }
}
struct A : app::OutOfLine {};
struct B : app::InUnion {};
struct C : app::U::InUnion {};
struct D : app::InFunction {};
"""


@pytest.fixture(autouse=True)
def _slow_grammar_load(monkeypatch: pytest.MonkeyPatch) -> None:
    # A cold C++ grammar load can take longer than the default probe timeout.
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")


def _build(root: Path, files: dict[str, bytes]) -> Path:
    for name, text in files.items():
        (root / name).write_bytes(text)
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        assert full_build(root, store)["errors"] == []
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _build(tmp_path, {"server.hpp": SERVER, "users.cpp": USERS})


def _inheritors(repo: Path, target: str) -> set[str]:
    result = query_graph(pattern="inheritors_of", target=target, repo_root=str(repo))
    assert result["status"] == "ok", result
    return {item["name"] for item in result["results"]}


def _route_count(repo: Path, source: str, target: str) -> int:
    result = query_graph(pattern="path_to", target=source, to=target, repo_root=str(repo))
    assert result["status"] == "ok", result
    return result["result_count"]


def _exported_subclasses(repo: Path, base: str) -> set[str]:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        data = export_graph_data(store)
    return {
        edge["source"].rpartition("::")[2].rpartition(".")[2]
        for edge in data["edges"]
        if edge["kind"] == "INHERITS" and edge["target"].endswith(f".{base}")
    }


def test_class_records_every_class_around_it() -> None:
    nodes, _ = CodeParser().parse_bytes(Path("server.hpp"), SERVER)
    chains = {
        node.name: node.extra.get("cpp_enclosing_classes")
        for node in nodes
        if node.kind == "Class"
    }
    assert chains == {"Server": "", "Conn": "Server", "Listener": "Server.Conn", "Near": "Server"}


def test_doubly_nested_base_is_not_reached_through_a_shorter_scope(repo: Path) -> None:
    assert _inheritors(repo, "Listener") == {"Near", "Far"}
    assert _route_count(repo, "Wrong", "Listener") == 0
    assert _route_count(repo, "AlsoWrong", "Listener") == 0
    assert _route_count(repo, "Near", "Listener") == 1


def test_export_draws_only_the_reachable_doubly_nested_base(repo: Path) -> None:
    assert _exported_subclasses(repo, "Listener") == {"Near", "Far"}


def test_class_whose_scope_cannot_be_named_is_never_a_qualified_base(
    tmp_path: Path,
) -> None:
    repo = _build(tmp_path, {"odd.cpp": ODD})
    assert _inheritors(repo, "OutOfLine") == set()
    assert _inheritors(repo, "InUnion") == {"C", "E"}
    assert _inheritors(repo, "InFunction") == set()
