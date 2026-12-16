"""A qualified C++ base is looked up from where the derived class is declared.

C++ looks up the first part of ``testing::Test`` from the scope that holds the
class being defined, then each scope around it. So a global
``class FooTest : public testing::Test`` can mean ``testing::Test``, but never
the repository's ``proj::testing::Test``, and ``util::Plain`` written inside
``namespace a`` cannot mean ``b::util::Plain``. ``inheritors_of`` and
``path_to`` used to admit any class whose namespaces merely ended with the
written scope, so they reported such bases as confident links.

A C++ class parsed before the namespace was recorded has no namespace on its
node. That is not the global namespace, so ``::Plain`` must not link to it.

Pins the review fixes to PR #1254 (qualified and templated C++ bases, #1252).
A false negative is better than a confident false positive (#943).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.tools.query import query_graph

HELPERS = b"""namespace proj { namespace testing { class Test {}; } }
namespace b { namespace util { class Plain {}; } }
"""

USERS = b"""#include "helpers.hpp"
class FooTest : public testing::Test {};
namespace proj { class FromProj : public testing::Test {}; }
namespace a { class FromA : public util::Plain {}; }
namespace b { class FromB : public util::Plain {}; }
namespace b { namespace deep { class FromDeep : public util::Plain {}; } }
"""


def _build(root: Path, files: dict[str, bytes]) -> Path:
    for name, text in files.items():
        (root / name).write_bytes(text)
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        assert full_build(root, store)["errors"] == []
    return root


@pytest.fixture(autouse=True)
def _slow_grammar_load(monkeypatch: pytest.MonkeyPatch) -> None:
    # A cold C++ grammar load can take longer than the default probe timeout.
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _build(tmp_path, {"helpers.hpp": HELPERS, "users.cpp": USERS})


def _inheritors(repo: Path, target: str) -> set[str]:
    result = query_graph(pattern="inheritors_of", target=target, repo_root=str(repo))
    assert result["status"] == "ok", result
    return {item["name"] for item in result["results"]}


def _route_count(repo: Path, source: str, target: str) -> int:
    result = query_graph(pattern="path_to", target=source, to=target, repo_root=str(repo))
    assert result["status"] == "ok", result
    return result["result_count"]


def test_global_class_cannot_reach_a_namespace_it_is_not_in(repo: Path) -> None:
    assert _inheritors(repo, "Test") == {"FromProj"}


def test_scope_is_looked_up_outwards_from_the_derived_class(repo: Path) -> None:
    assert _inheritors(repo, "Plain") == {"FromB", "FromDeep"}


def test_path_does_not_guess_through_an_unreachable_scope(repo: Path) -> None:
    assert _route_count(repo, "FooTest", "Test") == 0
    assert _route_count(repo, "FromA", "Plain") == 0
    assert _route_count(repo, "FromProj", "Test") == 1


def test_class_with_no_recorded_namespace_is_not_taken_as_global(tmp_path: Path) -> None:
    repo = _build(tmp_path, {
        "mine.hpp": b"namespace mine { class Plain {}; }\n",
        "users.cpp": b'#include "mine.hpp"\nclass A : public ::Plain {};\n',
    })
    assert _inheritors(repo, "Plain") == set()
    # A graph built before the namespace was recorded: the key is missing.
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        node = next(n for n in store.get_nodes_by_file(str(repo / "mine.hpp")) if n.name == "Plain")
        extra = dict(node.extra)
        extra.pop("cpp_namespace")
        store._conn.execute(
            "UPDATE nodes SET extra = ? WHERE qualified_name = ?",
            (json.dumps(extra), node.qualified_name),
        )
        store._conn.commit()
    assert _inheritors(repo, "Plain") == set()
