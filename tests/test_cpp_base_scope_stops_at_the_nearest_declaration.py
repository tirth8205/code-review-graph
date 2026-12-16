"""A qualified C++ base stops at the nearest scope that declares its first name.

C++ looks up ``Conn`` in ``Conn::Listener`` from the class being defined
outwards and stops at the first scope that declares it, so a nearer ``Conn``
hides the repository's global one. The check used to accept a match at any
depth, so a nearer name it could not see (a ``using`` declaration, a namespace
alias, a typedef, a template parameter, a class in the function around it, a
member a class around it inherits) let the base link to the hidden outer class
with no caveat. A nearer class that the graph does hold did not hide the outer
one either, so ``path_to`` and the exports still took the outer one.

Now a match in a nearer scope hides those further out, and a nearer name the
graph cannot follow gives no link. A false negative is better than a confident
false positive (#943).

Pins the review fixes to PR #1254 (qualified and templated C++ bases, #1252).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.tools.query import query_graph
from code_review_graph.visualization import export_graph_data

FILES = {
    "conn.hpp": b"struct Conn { struct Listener {}; };\n",
    # A using-declaration makes ``app::Conn`` mean ``ext::Conn``.
    "using_decl.cpp": b"""#include "conn.hpp"
namespace app {
using ext::Conn;
struct ViaUsingDecl : Conn::Listener {};
}
""",
    # The template parameter hides the global ``Policy``.
    "policy.hpp": b"struct Policy { struct Hooks {}; };\n",
    "engine.hpp": b"""#include "policy.hpp"
template <typename Policy>
struct Engine : Policy::Hooks {};
""",
    "util.hpp": b"namespace util { struct Plain {}; }\n",
    "alias.cpp": b"""#include "util.hpp"
namespace aliased {
namespace util = ::ext::util;
struct ViaAlias : util::Plain {};
}
""",
    # ``nested::util`` hides ``::util``; what it holds is not a class.
    "nested_using.cpp": b"""#include "util.hpp"
namespace nested {
namespace util { using ext::Plain; }
struct ViaNestedUsing : util::Plain {};
}
""",
    "nested_typedef.cpp": b"""#include "util.hpp"
namespace typed {
namespace util { typedef ext::Thing Plain; }
struct ViaNestedTypedef : util::Plain {};
}
""",
    # ``Conn`` is found as the member ``Outer`` inherits from ``Base``.
    "outer.cpp": b"""#include "conn.hpp"
struct Base { struct Conn { struct Listener {}; }; };
struct Outer : Base {
  struct ViaInherited : Conn::Listener {};
};
""",
    "local.cpp": b"""#include "conn.hpp"
void run() {
  struct Conn { struct Listener {}; };
  struct ViaLocal : Conn::Listener {};
}
""",
    # ``app2::Conn`` is declared here and defined out of line, so the graph
    # cannot place its ``Listener``.
    "forward.cpp": b"""#include "conn.hpp"
namespace app2 { struct Conn; }
struct app2::Conn { struct Listener {}; };
namespace app2 { struct ViaForward : Conn::Listener {}; }
""",
    # A member function defined outside its class also looks in that class.
    "member_body.cpp": b"""#include "conn.hpp"
struct Holder { void run(); };
void Holder::run() { struct InMemberBody : Conn::Listener {}; }
""",
    # Both classes are in the graph, in files other than the derived class's.
    "lib_util.hpp": b"namespace lib { namespace util { struct Plain {}; } }\n",
    "lib_user.cpp": b"""#include "util.hpp"
#include "lib_util.hpp"
namespace lib { struct Nearer : util::Plain {}; }
""",
    # Nothing nearer declares the first name, so these still link.
    "kept.cpp": b"""#include "conn.hpp"
template <typename T>
struct Generic : Conn::Listener {};
void use() { struct LocalKept : Conn::Listener {}; }
namespace keep {
namespace inner { struct Thing {}; }
struct ViaNested : inner::Thing {};
}
struct Shell {
  struct Part { struct Piece {}; };
  struct ViaMemberClass : Part::Piece {};
};
""",
}


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # A cold C++ grammar load can take longer than the default probe timeout.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
        root = tmp_path_factory.mktemp("cpp_nearest_scope")
        for name, text in FILES.items():
            (root / name).write_bytes(text)
        with GraphStore(root / ".code-review-graph" / "graph.db") as store:
            assert full_build(root, store)["errors"] == []
        yield root


def _qn(repo: Path, file_name: str, name: str) -> str:
    return f"{repo / file_name}::{name}"


def _inheritors(repo: Path, file_name: str, name: str) -> set[str]:
    result = query_graph(
        pattern="inheritors_of", target=_qn(repo, file_name, name), repo_root=str(repo),
    )
    assert result["status"] == "ok", result
    return {item["name"] for item in result["results"]}


def _route_count(repo: Path, source: str, target: str) -> int:
    result = query_graph(pattern="path_to", target=source, to=target, repo_root=str(repo))
    assert result["status"] == "ok", result
    return result["result_count"]


def _exported_bases(repo: Path) -> dict[str, str]:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        data = export_graph_data(store)
    return {
        edge["source"].rpartition("::")[2].rpartition(".")[2]: edge["target"]
        for edge in data["edges"]
        if edge["kind"] == "INHERITS"
    }


def test_nearer_name_the_graph_cannot_see_hides_the_outer_class(repo: Path) -> None:
    assert _inheritors(repo, "conn.hpp", "Conn.Listener") == {"Generic", "LocalKept"}
    assert _inheritors(repo, "policy.hpp", "Policy.Hooks") == set()
    assert _inheritors(repo, "util.hpp", "Plain") == set()
    for derived in (
        "ViaUsingDecl", "ViaInherited", "ViaLocal", "ViaForward", "InMemberBody",
    ):
        assert _route_count(repo, derived, _qn(repo, "conn.hpp", "Conn.Listener")) == 0
    assert _route_count(repo, "Engine", _qn(repo, "policy.hpp", "Policy.Hooks")) == 0
    for derived in ("ViaAlias", "ViaNestedUsing", "ViaNestedTypedef"):
        assert _route_count(repo, derived, _qn(repo, "util.hpp", "Plain")) == 0


def test_nearer_class_in_the_graph_hides_the_outer_one(repo: Path) -> None:
    assert _inheritors(repo, "lib_util.hpp", "Plain") == {"Nearer"}
    assert _route_count(repo, "Nearer", _qn(repo, "lib_util.hpp", "Plain")) == 1
    assert _route_count(repo, "Nearer", _qn(repo, "util.hpp", "Plain")) == 0


def test_export_draws_only_the_bases_lookup_reaches(repo: Path) -> None:
    bases = _exported_bases(repo)
    hidden = {
        "ViaUsingDecl", "Engine", "ViaAlias", "ViaNestedUsing", "ViaNestedTypedef",
        "ViaInherited", "ViaLocal", "ViaForward", "InMemberBody",
    }
    assert hidden.isdisjoint(bases), {name: bases[name] for name in hidden & bases.keys()}
    assert bases["Nearer"] == _qn(repo, "lib_util.hpp", "Plain")
    assert bases["Generic"] == _qn(repo, "conn.hpp", "Conn.Listener")
    assert bases["LocalKept"] == _qn(repo, "conn.hpp", "Conn.Listener")
    assert bases["ViaNested"] == _qn(repo, "kept.cpp", "Thing")
    assert bases["ViaMemberClass"] == _qn(repo, "kept.cpp", "Part.Piece")


def test_edge_records_what_hides_the_outer_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    parser = CodeParser()

    def lookup(file_name: str) -> dict[str, dict]:
        _, edges = parser.parse_bytes(Path(file_name), FILES[file_name])
        return {
            edge.source.rpartition("::")[2].rpartition(".")[2]: {
                key: value for key, value in edge.extra.items() if key.startswith("cpp_base_")
            }
            for edge in edges
            if edge.kind == "INHERITS"
        }

    assert lookup("using_decl.cpp")["ViaUsingDecl"]["cpp_base_hidden"] is True
    assert lookup("engine.hpp")["Engine"]["cpp_base_hidden"] is True
    assert lookup("alias.cpp")["ViaAlias"]["cpp_base_hidden"] is True
    assert lookup("local.cpp")["ViaLocal"]["cpp_base_min_depth"] == 1
    assert lookup("member_body.cpp")["InMemberBody"]["cpp_base_hidden"] is True
    assert lookup("nested_using.cpp")["ViaNestedUsing"]["cpp_base_min_depth"] == 1
    assert lookup("outer.cpp")["ViaInherited"]["cpp_base_min_depth"] == 1
    assert lookup("forward.cpp")["ViaForward"]["cpp_base_min_depth"] == 1
    kept = lookup("kept.cpp")
    assert kept["Generic"] == {"cpp_base_scope": "Conn"}
    assert kept["LocalKept"] == {"cpp_base_scope": "Conn"}
    assert kept["ViaNested"] == {"cpp_base_scope": "inner", "cpp_base_min_depth": 1}
    assert kept["ViaMemberClass"] == {"cpp_base_scope": "Part", "cpp_base_min_depth": 1}
