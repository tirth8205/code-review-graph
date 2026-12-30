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


def test_parser_persists_deduplicated_cross_file_scope_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    parser = CodeParser()
    nodes, _ = parser.parse_bytes(Path("out_of_line.hpp"), VISIBILITY_FILES["out_of_line.hpp"])
    file_node = next(node for node in nodes if node.kind == "File")
    declarations = file_node.extra["cpp_file_decls"]
    assert len(declarations) == len({json.dumps(item) for item in declarations})
    facts = {
        (name, tuple(scopes), tuple(inline), alias)
        for name, scopes, inline, alias in declarations
    }
    assert ("io", (), (), False) in facts
    assert ("Pipe", ("io",), (), False) in facts
    assert ("Pipe", ("io2",), (), False) in facts
    assert ("Sink", ("io2", "Pipe"), (), False) in facts

    inline_nodes, _ = parser.parse_bytes(
        Path("inline_namespaces.hpp"), VISIBILITY_FILES["inline_namespaces.hpp"],
    )
    inline_file = next(node for node in inline_nodes if node.kind == "File")
    inline_facts = {
        (name, tuple(scopes), tuple(inline), alias)
        for name, scopes, inline, alias in inline_file.extra["cpp_file_decls"]
    }
    assert ("util", ("nested_inline", "v1", "v2"), (1, 2), False) in inline_facts

    derived_nodes, derived_edges = parser.parse_bytes(
        Path("out_of_line_derived.cpp"), VISIBILITY_FILES["out_of_line_derived.cpp"],
    )
    relative = next(
        node for node in derived_nodes
        if node.kind == "Class" and node.name == "RelativeInOutOfLine"
    )
    assert "cpp_enclosing_classes" not in relative.extra
    relative_edge = next(
        edge for edge in derived_edges
        if edge.kind == "INHERITS" and edge.source.endswith("RelativeInOutOfLine")
    )
    assert relative_edge.extra["cpp_base_scope"] == "Conn"


VISIBILITY_FILES = {
    "outer.hpp": b"""struct Conn { struct Listener {}; };
struct Pipe { struct Sink {}; };
struct Root {};
namespace util { struct Plain {}; }
namespace nested_inline { namespace util { struct Plain {}; } }
namespace seg_a { namespace seg_b { struct Plain {}; } }
namespace ext { struct Conn { struct Listener {}; }; struct Plain {}; struct Root {}; }
""",
    "app_using.hpp": b"""namespace app {
namespace impl { struct Conn { struct Listener {}; }; }
using namespace impl;
}
""",
    "app_using.cpp": b"""#include "outer.hpp"
#include "app_using.hpp"
namespace app { struct ViaAppUsingDirective : Conn::Listener {}; }
""",
    "global_using.hpp": b"""namespace ext_impl { struct Conn { struct Listener {}; }; }
using namespace ext_impl;
""",
    "middle.hpp": b"#include \"global_using.hpp\"\n",
    "global_using.cpp": b"""#include "outer.hpp"
#include "middle.hpp"
struct ViaTransitiveGlobalUsingDirective : Conn::Listener {};
""",
    "global_using_direct.cpp": b"""#include "outer.hpp"
#include "global_using.hpp"
struct ViaDirectGlobalUsingDirective : Conn::Listener {};
""",
    "unrelated_using.cpp": b"using namespace std;\n",
    "unrelated_inline_using.hpp": b"inline namespace v_unrelated { using namespace std; }\n",
    "unrelated_using_user.cpp": b"""#include "outer.hpp"
struct ViaUnrelatedUsingDirective : Conn::Listener {};
""",
    "inline_namespaces.hpp": b"""namespace empty_inline_lib {
inline namespace v1 { namespace util {} }
}
namespace alias_lib {
inline namespace v2 { namespace util { using Plain = ext::Plain; } }
}
namespace nested_inline {
inline namespace v1 { inline namespace v2 { namespace util { using Plain = ext::Plain; } } }
}
""",
    "inline_namespace_user.cpp": b"""#include "outer.hpp"
#include "inline_namespaces.hpp"
namespace empty_inline_lib { struct ViaEmptyInlineNamespace : util::Plain {}; }
namespace alias_lib { struct ViaInlineNsAliasOnlyNamespace : util::Plain {}; }
namespace nested_inline { inline namespace v1 { struct ViaNestedInline : util::Plain {}; } }
""",
    "same_file_inline.cpp": b"""#include "outer.hpp"
namespace lib { inline namespace v1 { namespace util { struct Plain {}; } } }
namespace lib { struct ViaSameFileInlineNamespace : util::Plain {}; }
inline namespace global_v1 { namespace gutil { struct GlobalInlinePlain {}; } }
struct ViaSameFileGlobalInline : ::gutil::GlobalInlinePlain {};
""",
    "aliases.hpp": b"""namespace type_alias { using Conn = ext::Conn; }
namespace using_decl { using ext::Conn; }
namespace typedef_alias { typedef ext::Conn Conn; }
namespace namespace_alias { namespace Conn = ext; }
namespace inline_using_decl { inline namespace v1 { using ext::Conn; } }
namespace empty_namespace { namespace util {} }
namespace alias_only_namespace { namespace util { using Plain = ext::Plain; } }
namespace inline_alias_only { inline namespace v1 { namespace util { using Plain = ext::Plain; } } }
namespace inner_absolute { using Conn = ext::Conn; }
""",
    "aliases_user.cpp": b"""#include "outer.hpp"
#include "aliases.hpp"
namespace type_alias { struct ViaTypeAlias : Conn::Listener {}; }
namespace using_decl { struct ViaUsingDeclaration : Conn::Listener {}; }
namespace typedef_alias { struct ViaTypedef : Conn::Listener {}; }
namespace namespace_alias { struct ViaNamespaceAlias : Conn::Listener {}; }
namespace inline_using_decl { struct ViaInlineUsingDeclaration : Conn::Listener {}; }
namespace empty_namespace { struct ViaEmptyNamespace : util::Plain {}; }
namespace alias_only_namespace { struct ViaAliasOnlyNamespace : util::Plain {}; }
namespace inline_alias_only { struct ViaInlineAliasOnlyNamespace : util::Plain {}; }
namespace inner_absolute { struct ViaInnerAliasAbsolute : ::Conn::Listener {}; }
""",
    "global_alias.hpp": b"""using Conn = ext::Conn;
using Root = ext::Root;
namespace seg_a { namespace seg_b = ext; }
""",
    "global_alias_user.cpp": b"""#include "global_alias.hpp"
struct ViaGlobalAliasAbsolute : ::Conn::Listener {};
struct ViaGlobalRootAlias : ::Root {};
struct ViaSecondSegmentAlias : seg_a::seg_b::Plain {};
""",
    "same_file_root_alias.cpp": b"""using Root = ext::Root;
struct ViaSameFileRootAlias : ::Root {};
""",
    "out_of_line.hpp": b"""namespace io {}
namespace io2 {}
struct Pipe { struct Sink {}; };
struct io::Pipe { struct Sink {}; };
struct io2::Pipe { struct Sink; };
struct io2::Pipe::Sink {};
""",
    "out_of_line_user.cpp": b"""#include "outer.hpp"
#include "out_of_line.hpp"
namespace io { struct ViaOutOfLinePipe : Pipe::Sink {}; }
namespace io2 { struct ViaOutOfLineNestedSink : Pipe::Sink {}; }
""",
    "out_of_line_derived.cpp": b"""#include "outer.hpp"
namespace app { struct Conn { struct Listener {}; }; }
struct app::OutOfLineOwner {
  struct RelativeInOutOfLine : Conn::Listener {};
  struct AbsoluteInOutOfLine : ::Conn::Listener {};
};
""",
    "anonymous_hidden.cpp": b"""namespace {
struct Secret {};
template <class T> struct SecretTemplate {};
}
""",
    "anonymous_users.cpp": b"""
struct UsesSecret : Secret {};
struct UsesSecretTemplate : SecretTemplate<int> {};
namespace { struct OwnSecret {}; }
struct UsesOwnSecret : OwnSecret {};
""",
}


@pytest.fixture(scope="module")
def visibility_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
        root = tmp_path_factory.mktemp("cpp_cross_file_scope")
        for name, text in VISIBILITY_FILES.items():
            (root / name).write_bytes(text)
        with GraphStore(root / ".code-review-graph" / "graph.db") as store:
            assert full_build(root, store)["errors"] == []
        yield root


def _qualified_class(repo: Path, file_name: str, name: str) -> str:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        matches = [
            node for node in store.get_nodes_by_file(str(repo / file_name))
            if node.kind == "Class" and node.name == name
        ]
    assert len(matches) == 1, (file_name, name, matches)
    return matches[0].qualified_name


def _inheritors_of_qn(repo: Path, target: str) -> set[str]:
    result = query_graph(pattern="inheritors_of", target=target, repo_root=str(repo))
    assert result["status"] == "ok", result
    return {item["name"] for item in result["results"]}


def _route_count_to_qn(repo: Path, derived: str, target: str) -> int:
    result = query_graph(
        pattern="path_to",
        target=_qualified_class(repo, _derived_file(derived), derived),
        to=target,
        repo_root=str(repo),
    )
    assert result["status"] == "ok", result
    return result["result_count"]


def _derived_file(name: str) -> str:
    return {
        "ViaAppUsingDirective": "app_using.cpp",
        "ViaTransitiveGlobalUsingDirective": "global_using.cpp",
        "ViaDirectGlobalUsingDirective": "global_using_direct.cpp",
        "ViaUnrelatedUsingDirective": "unrelated_using_user.cpp",
        "ViaEmptyInlineNamespace": "inline_namespace_user.cpp",
        "ViaInlineNsAliasOnlyNamespace": "inline_namespace_user.cpp",
        "ViaNestedInline": "inline_namespace_user.cpp",
        "ViaSameFileInlineNamespace": "same_file_inline.cpp",
        "ViaSameFileGlobalInline": "same_file_inline.cpp",
        "ViaTypeAlias": "aliases_user.cpp",
        "ViaUsingDeclaration": "aliases_user.cpp",
        "ViaTypedef": "aliases_user.cpp",
        "ViaNamespaceAlias": "aliases_user.cpp",
        "ViaInlineUsingDeclaration": "aliases_user.cpp",
        "ViaEmptyNamespace": "aliases_user.cpp",
        "ViaAliasOnlyNamespace": "aliases_user.cpp",
        "ViaInlineAliasOnlyNamespace": "aliases_user.cpp",
        "ViaInnerAliasAbsolute": "aliases_user.cpp",
        "ViaGlobalAliasAbsolute": "global_alias_user.cpp",
        "ViaGlobalRootAlias": "global_alias_user.cpp",
        "ViaSecondSegmentAlias": "global_alias_user.cpp",
        "ViaSameFileRootAlias": "same_file_root_alias.cpp",
        "ViaOutOfLinePipe": "out_of_line_user.cpp",
        "ViaOutOfLineNestedSink": "out_of_line_user.cpp",
        "RelativeInOutOfLine": "out_of_line_derived.cpp",
        "AbsoluteInOutOfLine": "out_of_line_derived.cpp",
        "UsesSecret": "anonymous_users.cpp",
        "UsesSecretTemplate": "anonymous_users.cpp",
        "UsesOwnSecret": "anonymous_users.cpp",
    }[name]


def test_cross_file_directives_and_unrelated_translation_units(visibility_repo: Path) -> None:
    global_listener = _qn(visibility_repo, ("outer.hpp", "Conn.Listener"))
    assert "ViaAppUsingDirective" not in _inheritors_of_qn(visibility_repo, global_listener)
    assert "ViaTransitiveGlobalUsingDirective" not in _inheritors_of_qn(
        visibility_repo, global_listener,
    )
    assert "ViaDirectGlobalUsingDirective" not in _inheritors_of_qn(
        visibility_repo, global_listener,
    )
    assert "ViaUnrelatedUsingDirective" in _inheritors_of_qn(
        visibility_repo, global_listener,
    )
    assert _route_count_to_qn(visibility_repo, "ViaAppUsingDirective", global_listener) == 0
    assert _route_count_to_qn(
        visibility_repo, "ViaTransitiveGlobalUsingDirective", global_listener,
    ) == 0
    assert _route_count_to_qn(
        visibility_repo, "ViaDirectGlobalUsingDirective", global_listener,
    ) == 0
    assert _route_count_to_qn(
        visibility_repo, "ViaUnrelatedUsingDirective", global_listener,
    ) == 1


def test_cross_file_alias_namespace_and_out_of_line_facts(visibility_repo: Path) -> None:
    global_listener = _qn(visibility_repo, ("outer.hpp", "Conn.Listener"))
    global_plain = _qn(visibility_repo, ("outer.hpp", "Plain"))
    global_pipe_sink = _qn(visibility_repo, ("outer.hpp", "Pipe.Sink"))
    global_root = _qn(visibility_repo, ("outer.hpp", "Root"))
    with GraphStore(visibility_repo / ".code-review-graph" / "graph.db") as store:
        outer_plains = {
            node.extra.get("cpp_namespace"): node.qualified_name
            for node in store.get_nodes_by_file(str(visibility_repo / "outer.hpp"))
            if node.kind == "Class" and node.name == "Plain"
        }
    nested_inline_outer_plain = outer_plains["nested_inline.util"]
    seg_ab_plain = outer_plains["seg_a.seg_b"]
    no_global_listener = {
        "ViaTypeAlias",
        "ViaUsingDeclaration",
        "ViaTypedef",
        "ViaNamespaceAlias",
        "ViaInlineUsingDeclaration",
        "ViaGlobalAliasAbsolute",
        "ViaGlobalRootAlias",
        "ViaSameFileRootAlias",
        "ViaSecondSegmentAlias",
        "ViaOutOfLinePipe",
        "ViaOutOfLineNestedSink",
        "ViaEmptyInlineNamespace",
        "ViaEmptyNamespace",
        "ViaAliasOnlyNamespace",
        "ViaInlineAliasOnlyNamespace",
        "ViaInlineNsAliasOnlyNamespace",
        "ViaNestedInline",
        "RelativeInOutOfLine",
    }
    for name in no_global_listener:
        if name in {
            "ViaEmptyInlineNamespace", "ViaEmptyNamespace", "ViaAliasOnlyNamespace",
            "ViaInlineAliasOnlyNamespace", "ViaInlineNsAliasOnlyNamespace",
        }:
            target = global_plain
        elif name == "ViaNestedInline":
            target = nested_inline_outer_plain
        elif name == "ViaSecondSegmentAlias":
            target = seg_ab_plain
        elif name in {"ViaGlobalRootAlias", "ViaSameFileRootAlias"}:
            target = global_root
        elif name in {"ViaOutOfLinePipe", "ViaOutOfLineNestedSink"}:
            target = global_pipe_sink
        else:
            target = global_listener
        assert name not in _inheritors_of_qn(visibility_repo, target), name
        assert _route_count_to_qn(visibility_repo, name, target) == 0, name
    assert "ViaInnerAliasAbsolute" in _inheritors_of_qn(visibility_repo, global_listener)
    assert "AbsoluteInOutOfLine" in _inheritors_of_qn(visibility_repo, global_listener)
    assert _route_count_to_qn(
        visibility_repo, "AbsoluteInOutOfLine", global_listener,
    ) == 1
    assert "RelativeInOutOfLine" not in _inheritors_of_qn(
        visibility_repo, global_listener,
    )


def test_inline_namespace_lookup_keeps_the_nearest_same_file_class(
    visibility_repo: Path,
) -> None:
    target = _qualified_class(visibility_repo, "same_file_inline.cpp", "Plain")
    assert "ViaSameFileInlineNamespace" in _inheritors_of_qn(visibility_repo, target)
    assert _route_count_to_qn(visibility_repo, "ViaSameFileInlineNamespace", target) == 1
    global_inline = _qualified_class(
        visibility_repo, "same_file_inline.cpp", "GlobalInlinePlain",
    )
    assert "ViaSameFileGlobalInline" in _inheritors_of_qn(visibility_repo, global_inline)
    assert _route_count_to_qn(visibility_repo, "ViaSameFileGlobalInline", global_inline) == 1


def test_anonymous_namespace_bases_are_file_local_for_bare_and_templated_names(
    visibility_repo: Path,
) -> None:
    secret = _qualified_class(visibility_repo, "anonymous_hidden.cpp", "Secret")
    secret_template = _qualified_class(
        visibility_repo, "anonymous_hidden.cpp", "SecretTemplate",
    )
    own_secret = _qualified_class(visibility_repo, "anonymous_users.cpp", "OwnSecret")
    assert "UsesSecret" not in _inheritors_of_qn(visibility_repo, secret)
    assert "UsesSecretTemplate" not in _inheritors_of_qn(visibility_repo, secret_template)
    assert "UsesOwnSecret" in _inheritors_of_qn(visibility_repo, own_secret)
    assert _route_count_to_qn(visibility_repo, "UsesSecret", secret) == 0
    assert _route_count_to_qn(visibility_repo, "UsesSecretTemplate", secret_template) == 0
    assert _route_count_to_qn(visibility_repo, "UsesOwnSecret", own_secret) == 1


def test_full_and_seeded_exports_apply_the_same_cpp_base_rules_and_counts(
    visibility_repo: Path,
) -> None:
    with GraphStore(visibility_repo / ".code-review-graph" / "graph.db") as store:
        full = export_graph_data(store)
        bases = {
            edge["source"].partition("::")[2]: edge["target"]
            for edge in full["edges"]
            if edge["kind"] == "INHERITS"
        }
        assert "ViaUnrelatedUsingDirective" in bases
        assert "ViaSameFileInlineNamespace" in bases
        assert "UsesOwnSecret" in bases
        for name in (
            "ViaAppUsingDirective",
            "ViaTransitiveGlobalUsingDirective",
            "ViaDirectGlobalUsingDirective",
            "ViaTypeAlias",
            "ViaUsingDeclaration",
            "ViaTypedef",
            "ViaNamespaceAlias",
            "ViaInlineUsingDeclaration",
            "ViaGlobalAliasAbsolute",
            "ViaGlobalRootAlias",
            "ViaSameFileRootAlias",
            "ViaSecondSegmentAlias",
            "ViaOutOfLinePipe",
            "ViaOutOfLineNestedSink",
            "ViaEmptyInlineNamespace",
            "ViaEmptyNamespace",
            "ViaAliasOnlyNamespace",
            "ViaInlineAliasOnlyNamespace",
            "ViaInlineNsAliasOnlyNamespace",
            "ViaNestedInline",
            "RelativeInOutOfLine",
            "UsesSecret",
            "UsesSecretTemplate",
        ):
            assert name not in bases, name
        assert bases["ViaSameFileGlobalInline"] == _qualified_class(
            visibility_repo, "same_file_inline.cpp", "GlobalInlinePlain",
        )
        assert bases["AbsoluteInOutOfLine"] == _qn(
            visibility_repo, ("outer.hpp", "Conn.Listener"),
        )
        assert bases["ViaInnerAliasAbsolute"] == _qn(
            visibility_repo, ("outer.hpp", "Conn.Listener"),
        )
        assert bases["ViaSameFileInlineNamespace"] == _qualified_class(
            visibility_repo, "same_file_inline.cpp", "Plain",
        )
        assert bases["UsesOwnSecret"] == _qualified_class(
            visibility_repo, "anonymous_users.cpp", "OwnSecret",
        )

        for seed in (
            "ViaAppUsingDirective",
            "ViaSameFileInlineNamespace",
            "UsesSecret",
            "UsesSecretTemplate",
            "UsesOwnSecret",
        ):
            seeded = export_graph_data(store, seed_symbols=[seed], depth=2)
            spec = NeighbourhoodSpec.from_args(seed_symbols=[seed], depth=2).validate()
            assert json.dumps(seeded) == json.dumps(extract(full, spec)), seed
            assert seeded["neighbourhood"]["total_edges"] == len(full["edges"]), seed


def test_relative_include_suffix_and_malformed_file_extra_are_safe(
    visibility_repo: Path,
) -> None:
    derived_file = str(visibility_repo / "global_using.cpp")
    unrelated_file = str(visibility_repo / "unrelated_using.cpp")
    with GraphStore(visibility_repo / ".code-review-graph" / "graph.db") as store:
        row = store._conn.execute(
            "SELECT id, target_qualified FROM edges WHERE kind = 'IMPORTS_FROM' "
            "AND source_qualified = ? AND target_qualified = ?",
            (derived_file, "middle.hpp"),
        ).fetchone()
        assert row is not None
        store._conn.execute(
            "UPDATE edges SET target_qualified = ? WHERE id = ?",
            ("./middle.hpp", row["id"]),
        )
        store._conn.commit()
    try:
        global_listener = _qn(visibility_repo, ("outer.hpp", "Conn.Listener"))
        assert "ViaTransitiveGlobalUsingDirective" not in _inheritors_of_qn(
            visibility_repo, global_listener,
        )
    finally:
        with GraphStore(visibility_repo / ".code-review-graph" / "graph.db") as store:
            store._conn.execute(
                "UPDATE edges SET target_qualified = ? WHERE source_qualified = ? "
                "AND target_qualified = ?",
                ("middle.hpp", derived_file, "./middle.hpp"),
            )
            store._conn.commit()

    with GraphStore(visibility_repo / ".code-review-graph" / "graph.db") as store:
        row = store._conn.execute(
            "SELECT id, extra FROM nodes WHERE kind = 'File' AND file_path = ?",
            (unrelated_file,),
        ).fetchone()
        assert row is not None
        original_extra = row["extra"]
        store._conn.execute("UPDATE nodes SET extra = ? WHERE id = ?", ("{bad", row["id"]))
        store._conn.commit()
        try:
            declarations, directives = store.get_cpp_base_scope_facts(
                str(visibility_repo / "unrelated_using_user.cpp"),
            )
            # Non-alias namespaces/out-of-line facts and non-global header facts load cleanly
            # without crashing on malformed JSON in another File row.
            assert isinstance(declarations, list)
            assert isinstance(directives, list)
            assert all(
                not (d.scopes == () and d.inline == ()) for d in directives
            )
        finally:
            store._conn.execute(
                "UPDATE nodes SET extra = ? WHERE id = ?",
                (original_extra, row["id"]),
            )
            store._conn.commit()


def test_inheritance_index_does_not_bind_scoped_cpp_base_to_same_file_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "30")
    source = (
        b"struct Plain { void ping() {} };\n"
        b"struct FromOther : ext::Plain { void run() { this->ping(); } };\n"
    )
    (tmp_path / "users.cpp").write_bytes(source)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        from code_review_graph.inheritance import InheritanceIndex

        import_targets, _, raw_imports = store._import_evidence()
        index = InheritanceIndex(store._conn, import_targets, raw_imports)
        derived_qn = f"{tmp_path / 'users.cpp'}::FromOther"
        parents, unknown = index._parents_of(derived_qn)
        assert parents == []
        assert unknown is True
