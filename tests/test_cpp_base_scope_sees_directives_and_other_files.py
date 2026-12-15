"""A qualified C++ base is not linked past a nearer scope that names it elsewhere.

C++ looks up ``Conn`` in ``Conn::Listener`` from the derived class outwards
and stops at the first scope that declares it. The check only looked at
declarations in the derived class's own file, and missed some even there, so
each of these linked the base to an outer class that C++ does not reach:

- ``using namespace impl;`` around the class brings ``impl::Conn`` in first.
- ``struct net::Session { ... };`` in the same file declares ``Session`` in
  ``net``, but only a plainly named class was counted.
- ``namespace lib { inline namespace v1 { namespace util { ... } } }`` in
  another file puts ``util`` in ``lib``, but the graph did not record which
  namespaces are inline.
- a class in another file's anonymous namespace was taken as the match,
  though only files that include that one can see it.
- a class in ``lib2::util``, or a forward declaration of ``io::Pipe``, in
  another file shows that the nearer scope declares the name.

Now each gives the class C++ reaches, or no link when the graph cannot tell.
A false negative is better than a confident false positive (#943).

Pins the review fixes to PR #1254 (qualified and templated C++ bases, #1252).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.neighbourhood import NeighbourhoodSpec, extract
from code_review_graph.parser import CodeParser
from code_review_graph.tools.query import query_graph
from code_review_graph.visualization import export_graph_data

FILES = {
    "conn.hpp": b"struct Conn { struct Listener {}; };\n",
    "using_directive.cpp": b"""#include "conn.hpp"
namespace app {
namespace impl { struct Conn { struct Listener {}; }; }
using namespace impl;
struct ViaDirective : Conn::Listener {};
}
""",
    # ``net::Session`` is declared in a header outside the repository.
    "session.hpp": b"struct Session { struct Hook {}; };\n",
    "out_of_line.cpp": b"""#include "session.hpp"
#include <net/session_fwd.h>
struct net::Session { struct Hook {}; };
namespace net { struct ViaOutOfLine : Session::Hook {}; }
""",
    "plain.hpp": b"namespace util { struct Plain {}; }\n",
    "lib.hpp": b"namespace lib { inline namespace v1 { namespace util { struct Plain {}; } } }\n",
    "inline_user.cpp": b"""#include "plain.hpp"
#include "lib.hpp"
namespace lib { struct ViaInline : util::Plain {}; }
""",
    # ``lib2::util::Plain`` is an alias, but ``Helper`` shows ``lib2::util``.
    "lib2_util.hpp": b"""namespace lib2 { namespace util {
struct Helper {};
using Plain = ext::Plain;
} }
""",
    "known_namespace.cpp": b"""#include "plain.hpp"
#include "lib2_util.hpp"
namespace lib2 { struct ViaKnownNamespace : util::Plain {}; }
""",
    "pipe.hpp": b"struct Pipe { struct Sink {}; };\n",
    "io_pipe.hpp": b"""namespace io { struct Pipe; }
struct io::Pipe { struct Sink {}; };
""",
    "other_out_of_line.cpp": b"""#include "pipe.hpp"
#include "io_pipe.hpp"
namespace io { struct ViaOtherOutOfLine : Pipe::Sink {}; }
""",
    "hidden.cpp": b"namespace tools { namespace { struct Gadget {}; } }\n",
    "anonymous_user.cpp": b"""#include <ext/tools.hpp>
struct ViaOtherAnonymous : tools::Gadget {};
""",
    # Still linked: nothing nearer declares the first name.
    "kept.cpp": b"""#include "conn.hpp"
namespace kit { namespace { struct Part {}; } }
struct ViaOwnAnonymous : kit::Part {};
using namespace std;
namespace proj {
namespace testing { struct Test {}; }
struct ViaDeeperThanDirective : testing::Test {};
}
struct ViaRoot : ::Conn::Listener {};
""",
}

WRONG = {
    "ViaDirective": ("conn.hpp", "Conn.Listener"),
    "ViaOutOfLine": ("session.hpp", "Session.Hook"),
    "ViaInline": ("plain.hpp", "Plain"),
    "ViaKnownNamespace": ("plain.hpp", "Plain"),
    "ViaOtherOutOfLine": ("pipe.hpp", "Pipe.Sink"),
    "ViaOtherAnonymous": ("hidden.cpp", "Gadget"),
}

UNLINKED = WRONG.keys() - {"ViaInline"}

LINKED = {
    "ViaInline": ("lib.hpp", "Plain"),
    "ViaOwnAnonymous": ("kept.cpp", "Part"),
    "ViaDeeperThanDirective": ("kept.cpp", "Test"),
    "ViaRoot": ("conn.hpp", "Conn.Listener"),
}


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # A cold C++ grammar load can take longer than the default probe timeout.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
        root = tmp_path_factory.mktemp("cpp_scope_elsewhere")
        for name, text in FILES.items():
            (root / name).write_bytes(text)
        with GraphStore(root / ".code-review-graph" / "graph.db") as store:
            assert full_build(root, store)["errors"] == []
        yield root


def _qn(repo: Path, place: tuple[str, str]) -> str:
    return f"{repo / place[0]}::{place[1]}"


def _inheritors(repo: Path, place: tuple[str, str]) -> set[str]:
    result = query_graph(pattern="inheritors_of", target=_qn(repo, place), repo_root=str(repo))
    assert result["status"] == "ok", result
    return {item["name"] for item in result["results"]}


def _route_count(repo: Path, source: str, place: tuple[str, str]) -> int:
    result = query_graph(
        pattern="path_to", target=source, to=_qn(repo, place), repo_root=str(repo),
    )
    assert result["status"] == "ok", result
    return result["result_count"]


def test_inheritors_skip_an_outer_class_a_nearer_scope_hides(repo: Path) -> None:
    for derived, place in WRONG.items():
        assert derived not in _inheritors(repo, place), derived
    for derived, place in LINKED.items():
        assert derived in _inheritors(repo, place), derived


def test_path_to_takes_no_route_through_the_hidden_class(repo: Path) -> None:
    for derived, place in WRONG.items():
        assert _route_count(repo, derived, place) == 0, derived
    for derived, place in LINKED.items():
        assert _route_count(repo, derived, place) == 1, derived


def test_export_draws_only_the_bases_lookup_reaches(repo: Path) -> None:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        data = export_graph_data(store)
    bases = {
        edge["source"].rpartition("::")[2]: edge["target"]
        for edge in data["edges"]
        if edge["kind"] == "INHERITS"
    }
    assert UNLINKED.isdisjoint(bases), {name: bases[name] for name in UNLINKED & bases.keys()}
    for derived, place in LINKED.items():
        assert bases[derived] == _qn(repo, place), derived


def test_seeded_view_matches_the_full_read(repo: Path) -> None:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        full = export_graph_data(store)
        for seed in ("Listener", "Plain", "Gadget", "Hook", "Sink"):
            seeded = export_graph_data(store, seed_symbols=[seed])
            spec = NeighbourhoodSpec.from_args(seed_symbols=[seed]).validate()
            assert json.dumps(seeded) == json.dumps(extract(full, spec)), seed


def test_parser_records_directives_out_of_line_classes_and_inline_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    parser = CodeParser()

    def base_extra(file_name: str) -> dict[str, dict]:
        _, edges = parser.parse_bytes(Path(file_name), FILES[file_name])
        return {
            edge.source.rpartition("::")[2]: {
                key: value for key, value in edge.extra.items() if key.startswith("cpp_base_")
            }
            for edge in edges
            if edge.kind == "INHERITS"
        }

    assert base_extra("using_directive.cpp")["ViaDirective"]["cpp_base_hidden"] is True
    assert base_extra("out_of_line.cpp")["ViaOutOfLine"]["cpp_base_min_depth"] == 1
    assert base_extra("kept.cpp")["ViaDeeperThanDirective"] == {
        "cpp_base_scope": "testing", "cpp_base_min_depth": 1,
    }

    nodes, _ = parser.parse_bytes(
        Path("nested.hpp"),
        b"namespace a::inline b { struct X {}; }\ninline namespace v2 { struct Y {}; }\n",
    )
    scopes = {
        node.name: (node.extra.get("cpp_namespace"), node.extra.get("cpp_inline_namespaces"))
        for node in nodes
        if node.kind == "Class"
    }
    assert scopes == {"X": ("a.b", [1]), "Y": ("v2", [0])}
