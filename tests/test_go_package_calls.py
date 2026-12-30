"""Go package calls resolve only with package identity and lexical evidence."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from code_review_graph.cli import main
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import get_db_path, incremental_update
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools import query_graph
from code_review_graph.tools.build import build_or_update_graph


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _fixture(root: Path, files: dict[str, str]) -> None:
    (root / ".code-review-graph").mkdir()
    _write(root, "go.mod", "module example.com/demo\n\ngo 1.23\n")
    for filename, source in files.items():
        _write(root, filename, source)


def _build(root: Path) -> None:
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result["status"] == "ok", result
    assert not result.get("errors"), result
    assert not result.get("warnings"), result


def _update(root: Path, relative: str) -> None:
    with GraphStore(get_db_path(root)) as store:
        changes = incremental_update(root, store, changed_files=[relative])
        assert changes["files_updated"] and not changes["errors"], changes
        result = run_post_processing(store)
        assert not result.get("warnings"), result


def _query(root: Path, pattern: str, target: str) -> dict:
    return query_graph(pattern, target, repo_root=str(root))


def _qualified(root: Path, relative: str, name: str) -> str:
    return f"{(root / relative).resolve().as_posix()}::{name}"


def _call_targets(root: Path, caller: str) -> list[str]:
    return [
        result["qualified_name"] for result in _query(root, "callees_of", caller)["results"]
    ]


def test_build_and_query_go_package_functions(tmp_path, monkeypatch, capsys):
    _fixture(tmp_path, {
        "check.go": "package demo\nfunc Check() { assertEqual(); localHelper() }\n"
        "func localHelper() {}\n",
        "assertions.go": "package demo\nfunc assertEqual() {}\n",
        "check_test.go": "package demo\nimport \"testing\"\n"
        "func TestCheck(t *testing.T) { assertEqual(); testHelper() }\n",
        "assertions_test.go": "package demo\nfunc testHelper() {}\n",
    })
    monkeypatch.setattr(sys, "argv", ["code-review-graph", "build", "--repo", str(tmp_path)])
    main()
    assert "Full build: 4 files" in capsys.readouterr().out
    monkeypatch.setattr(
        sys, "argv",
        ["code-review-graph", "query", "callees_of", "Check", "--repo", str(tmp_path)],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert {node["qualified_name"] for node in result["results"]} == {
        _qualified(tmp_path, "assertions.go", "assertEqual"),
        _qualified(tmp_path, "check.go", "localHelper"),
    }
    assert {edge["target"]: edge["confidence_tier"] for edge in result["edges"]} == {
        _qualified(tmp_path, "assertions.go", "assertEqual"): "INFERRED",
        _qualified(tmp_path, "check.go", "localHelper"): "EXTRACTED",
    }
    assert set(_call_targets(tmp_path, "TestCheck")) == {
        _qualified(tmp_path, "assertions.go", "assertEqual"),
        _qualified(tmp_path, "assertions_test.go", "testHelper"),
    }
    assert [
        node["name"] for node in _query(tmp_path, "tests_for", "assertEqual")["results"]
    ] == ["TestCheck"]


def test_go_package_call_and_declared_receiver_keep_distinct_targets(tmp_path):
    _fixture(tmp_path, {
        "caller.go": "package demo\nfunc Both(value *T) { Touch(); value.Touch() }\n",
        "functions.go": "package demo\nfunc Touch() {}\n",
        "types.go": "package demo\ntype T struct{}\ntype Other struct{}\n",
        "methods.go": "package demo\nfunc (*T) Touch() {}\nfunc (*Other) Touch() {}\n",
    })

    _build(tmp_path)

    assert set(_call_targets(tmp_path, "Both")) == {
        _qualified(tmp_path, "functions.go", "Touch"),
        _qualified(tmp_path, "methods.go", "T.Touch"),
    }


@pytest.mark.parametrize(
    ("filename", "source", "definition"),
    [
        ("sub/helpers.go", "package demo\nfunc Helper() {}\n", "Helper"),
        ("helpers.go", "package other\nfunc Helper() {}\n", "Helper"),
        ("helpers_test.go", "package demo_test\nfunc Helper() {}\n", "Helper"),
        ("helpers_test.go", "package demo\nfunc Helper() {}\n", "Helper"),
        ("helpers.go", "package demo\ntype T struct{}\nfunc (T) Helper() {}\n", "T.Helper"),
    ],
)
def test_go_bare_name_is_not_a_match(filename, source, definition, tmp_path):
    _fixture(tmp_path, {
        "check.go": "package demo\nfunc Check() { Helper() }\n",
        filename: source,
    })
    _build(tmp_path)

    assert _call_targets(tmp_path, "Check") == ["Helper"]
    assert _query(
        tmp_path, "callers_of", _qualified(tmp_path, filename, definition),
    )["results"] == []


@pytest.mark.parametrize(
    ("caller", "caller_name"),
    [
        ("func Check(Helper func()) { Helper() }", "Check"),
        ("func Check() (Helper func()) { Helper = func() {}; Helper(); return }", "Check"),
        ("type T func()\nfunc (Helper T) Check() { Helper() }", "T.Check"),
        ("func Check() { _ = func(Helper func()) { Helper() } }", "Check"),
        ("func Check() { var (\nHelper = func() {}\n); Helper() }", "Check"),
        ("func Check() { for _, Helper := range []func(){func(){}} { Helper() } }", "Check"),
        ("func Check() { if Helper := func() {}; true { Helper() } }", "Check"),
        ("func Check(ch chan func()) { select { case Helper := <-ch: Helper() } }", "Check"),
        ("func Check(v any) { switch Helper := v.(type) { case func(): Helper() } }", "Check"),
        ("func Check[Helper ~int](v int) { _ = Helper(v) }", "Check"),
        ("type T[P ~int] struct{}\nfunc (r T[Helper]) Check(v int) { _ = Helper(v) }", "T.Check"),
    ],
)
def test_go_lexical_bindings_are_not_package_calls(caller, caller_name, tmp_path):
    _fixture(tmp_path, {
        "check.go": f"package demo\n{caller}\n",
        "helpers.go": "package demo\nfunc Helper() {}\n",
    })
    _build(tmp_path)

    targets = _call_targets(tmp_path, _qualified(tmp_path, "check.go", caller_name))
    assert targets == ["Helper"]


def test_go_binding_starts_after_initializer_and_ends_with_block(tmp_path):
    _fixture(tmp_path, {
        "check.go": (
            "package demo\n"
            "func Check() {\n"
            "    {\n"
            "        Helper := Helper()\n"
            "        Helper()\n"
            "    }\n"
            "    Helper()\n"
            "}\n"
        ),
        "helpers.go": "package demo\nfunc Helper() func() { return func() {} }\n",
    })
    _build(tmp_path)

    callees = _query(tmp_path, "callees_of", "Check")["results"]
    assert {row["call_site"]["line"]: row["qualified_name"] for row in callees} == {
        4: _qualified(tmp_path, "helpers.go", "Helper"),
        5: "Helper",
        7: _qualified(tmp_path, "helpers.go", "Helper"),
    }


def test_go_dot_import_does_not_hide_package_functions(tmp_path):
    _fixture(tmp_path, {
        "check.go": (
            "package demo\nimport . \"fmt\"\nfunc Check() { Helper(); unexported(); Println() }\n"
        ),
        "helper.go": "package demo\nfunc Helper() {}\nfunc unexported() {}\n",
    })
    _build(tmp_path)
    targets = _call_targets(tmp_path, "Check")
    assert _qualified(tmp_path, "helper.go", "Helper") in targets
    assert _qualified(tmp_path, "helper.go", "unexported") in targets
    assert "Println" in targets  # The stdlib is not indexed by this fixture.


def test_go_duplicate_and_incrementally_replaced_candidates(tmp_path):
    _fixture(tmp_path, {
        "check_test.go": (
            "package demo\nimport \"testing\"\nfunc TestCheck(t *testing.T) { Helper() }\n"
        ),
        "one.go": "package demo\nfunc Helper() {}\n",
    })
    _build(tmp_path)
    assert _call_targets(tmp_path, "TestCheck") == [_qualified(tmp_path, "one.go", "Helper")]

    _write(tmp_path, "two.go", "package demo\nfunc Helper() {}\n")
    _update(tmp_path, "two.go")
    results = _query(tmp_path, "callees_of", "TestCheck")["results"]
    assert results[0]["resolution"] == "ambiguous"
    assert set(results[0]["candidates"]) == {
        _qualified(tmp_path, "one.go", "Helper"),
        _qualified(tmp_path, "two.go", "Helper"),
    }

    _write(tmp_path, "one.go", "package other\nfunc Helper() {}\n")
    _update(tmp_path, "one.go")
    live_helper = _qualified(tmp_path, "two.go", "Helper")
    assert _call_targets(tmp_path, "TestCheck") == [live_helper]
    assert [
        row["name"] for row in _query(tmp_path, "tests_for", live_helper)["results"]
    ] == ["TestCheck"]

    # A stale-file reconciliation can prune targets before reparsing callers.
    # The written call must survive even when its selected target is deleted.
    (tmp_path / "two.go").unlink()
    with GraphStore(get_db_path(tmp_path)) as store:
        assert store.remove_file_permanently((tmp_path / "two.go").as_posix())
        assert [
            edge.source_qualified for edge in store.get_edges_by_target(
                _qualified(tmp_path, "check_test.go", "TestCheck"),
            ) if edge.kind == "TESTED_BY"
        ] == ["Helper"]
    assert _call_targets(tmp_path, "TestCheck") == ["Helper"]

    _write(tmp_path, "three.go", "package demo\nfunc Helper() {}\n")
    _update(tmp_path, "three.go")
    replacement = _qualified(tmp_path, "three.go", "Helper")
    assert _call_targets(tmp_path, "TestCheck") == [replacement]
    assert [
        row["name"] for row in _query(tmp_path, "tests_for", replacement)["results"]
    ] == ["TestCheck"]


def test_same_file_go_function_wins_over_a_copy_in_another_file(tmp_path):
    # Go builds a file with its own declarations, so the copy in other.go is
    # either left out of that build or a compile error.
    _fixture(tmp_path, {
        "check.go": "package demo\nfunc Check() { Helper() }\nfunc Helper() {}\n",
        "other.go": "package demo\nfunc Helper() {}\n",
    })
    _build(tmp_path)
    assert _call_targets(tmp_path, "Check") == [_qualified(tmp_path, "check.go", "Helper")]


def test_go_testdata_programs_keep_their_own_helpers(tmp_path):
    _fixture(tmp_path, {
        "testdata/a.go": "package main\nfunc main() { check() }\nfunc check() {}\n",
        "testdata/b.go": "package main\nfunc main() { check() }\nfunc check() {}\n",
    })
    _build(tmp_path)

    for name in ("a", "b"):
        result = _query(tmp_path, "callees_of", _qualified(tmp_path, f"testdata/{name}.go", "main"))
        assert [node["qualified_name"] for node in result["results"]] == [
            _qualified(tmp_path, f"testdata/{name}.go", "check"),
        ]
        assert result["edges"][0]["confidence_tier"] == "EXTRACTED"


def test_go_bare_calls_at_distinct_offsets_have_independent_evidence(tmp_path):
    _fixture(tmp_path, {
        "check.go": "package demo\nfunc Check() { Helper(); { Helper := func(){}; Helper() } }\n",
        "helper.go": "package demo\nfunc Helper() {}\n",
    })
    _build(tmp_path)
    assert set(_call_targets(tmp_path, "Check")) == {
        _qualified(tmp_path, "helper.go", "Helper"), "Helper",
    }


def test_go_alternative_platform_files_keep_their_same_file_calls(tmp_path):
    _fixture(tmp_path, {
        "helper_linux.go": "package demo\nfunc LinuxCheck() { Helper() }\nfunc Helper() {}\n",
        "helper_windows.go": "package demo\nfunc WindowsCheck() { Helper() }\nfunc Helper() {}\n",
    })
    _build(tmp_path)

    for platform in ("Linux", "Windows"):
        result = _query(tmp_path, "callees_of", f"{platform}Check")
        expected = _qualified(tmp_path, f"helper_{platform.lower()}.go", "Helper")
        assert [node["qualified_name"] for node in result["results"]] == [expected]
        assert result["edges"][0]["confidence_tier"] == "EXTRACTED"


def test_go_reviewer_keeps_calls_in_a_partially_parsed_file(tmp_path):
    _fixture(tmp_path, {
        "run.go": (
            "package demo\nfunc helper() int { return 1 }\n"
            "func Run() int {\n"
            "    make := func(n int) int { return n }\n"
            "    return make(1 - 1) + helper()\n"
            "}\n"
        ),
        "other.go": "package demo\nfunc Other() int { return helper() }\n",
    })
    _build(tmp_path)

    helper = _qualified(tmp_path, "run.go", "helper")
    assert helper in _call_targets(tmp_path, "Run")
    assert helper in _call_targets(tmp_path, "Other")
    assert {r["name"] for r in _query(tmp_path, "callers_of", helper)["results"]} == {
        "Run", "Other",
    }


def test_go_reviewer_keeps_type_conversion_edges(tmp_path):
    _fixture(tmp_path, {
        "convert.go": (
            "package demo\ntype Celsius float64\n"
            "func Convert(x float64) Celsius { return Celsius(x) }\n"
        ),
    })
    _build(tmp_path)

    celsius = _qualified(tmp_path, "convert.go", "Celsius")
    assert celsius in _call_targets(tmp_path, "Convert")
    assert {r["name"] for r in _query(tmp_path, "callers_of", celsius)["results"]} == {
        "Convert",
    }


def test_go_reviewer_keeps_local_and_dot_imported_calls(tmp_path):
    _fixture(tmp_path, {
        "check.go": (
            'package demo\nimport . "fmt"\nimport . "example.com/demo/util"\n'
            'func Helper() {}\nfunc Check() { Helper(); NewClient(); Shared(); Println("ok") }\n'
        ),
        "client.go": "package demo\nfunc NewClient() {}\n",
        "util/util.go": "package util\nfunc Shared() {}\n",
        "other/other.go": "package other\nfunc Shared() {}\n",
    })
    _build(tmp_path)

    assert {
        _qualified(tmp_path, "check.go", "Helper"),
        _qualified(tmp_path, "client.go", "NewClient"),
        _qualified(tmp_path, "util/util.go", "Shared"),
    } <= set(_call_targets(tmp_path, "Check"))


@pytest.mark.parametrize(("caller", "definition", "tag"), [
    ("run.go", "helper_linux.go", ""),
    ("run.go", "helper_linux_amd64.go", ""),
    ("run.go", "helper_amd64.go", ""),
    ("run_linux.go", "helper.go", ""),
    ("run.go", "helper.go", "//go:build linux\n\n"),
    ("run.go", "helper.go", "// +build linux\n\n"),
])
def test_go_reviewer_keeps_unique_platform_calls(caller, definition, tag, tmp_path):
    _fixture(tmp_path, {
        caller: "package demo\nfunc Run() { helper() }\n",
        definition: tag + "package demo\nfunc helper() {}\n",
    })
    _build(tmp_path)

    helper = _qualified(tmp_path, definition, "helper")
    assert helper in _call_targets(tmp_path, "Run")
    assert {r["name"] for r in _query(tmp_path, "callers_of", helper)["results"]} == {"Run"}


def test_go_reviewer_keeps_ambiguous_platform_callers(tmp_path):
    _fixture(tmp_path, {
        "run.go": "package demo\nfunc Run() { platformInit(); platformInit() }\n"
        "func Start() { Run() }\n",
        "init_linux.go": "package demo\nfunc platformInit() {}\n",
        "init_windows.go": "package demo\nfunc platformInit() {}\n",
    })
    _build(tmp_path)

    call = _query(tmp_path, "callees_of", "Run")["results"][0]
    assert call["resolution"] == "ambiguous"
    for filename in ("init_linux.go", "init_windows.go"):
        target = _qualified(tmp_path, filename, "platformInit")
        one_hop = _query(tmp_path, "callers_of", target)["results"]
        assert [r["name"] for r in one_hop] == ["Run"]
        assert one_hop[0]["target_resolution"] == "unresolved"
        two_hops = query_graph(
            "callers_of", target, repo_root=str(tmp_path), depth=2,
        )["results"]
        assert [r["name"] for r in two_hops] == ["Run", "Start"]
        assert all(r["target_resolution"] == "unresolved" for r in two_hops)
        direct = query_graph(
            "callers_of", target, repo_root=str(tmp_path), depth=2, resolution="direct",
        )["results"]
        assert direct == []


def test_go_reviewer_update_reindexes_pre_identity_go_files(tmp_path):
    _fixture(tmp_path, {
        "check.go": "package demo\nfunc Check() { helper() }\n",
        "helper.go": "package demo\nfunc helper() {}\n",
    })
    _build(tmp_path)
    helper_file = (tmp_path / "helper.go").as_posix()
    with GraphStore(get_db_path(tmp_path)) as store:
        store._conn.execute(
            "UPDATE nodes SET extra = '{}' WHERE kind = 'File' AND file_path = ?",
            (helper_file,),
        )
        store.set_metadata("go_identity_version", "0")
        store.commit()

    _update(tmp_path, "check.go")
    helper = _qualified(tmp_path, "helper.go", "helper")
    assert helper in _call_targets(tmp_path, "Check")


def test_go_reviewer_deduplicates_same_binding_on_one_line(tmp_path):
    _fixture(tmp_path, {
        "check.go": "package demo\nfunc Check() { helper(); helper() }\n",
        "helper.go": "package demo\nfunc helper() {}\n",
    })
    _build(tmp_path)

    helper = _qualified(tmp_path, "helper.go", "helper")
    assert _call_targets(tmp_path, "Check") == [helper]
    assert [r["name"] for r in _query(tmp_path, "callers_of", helper)["results"]] == ["Check"]


def test_go_helper_budget_counts_distinct_callers(tmp_path):
    tests = "\n".join(
        f"func TestCase{index}(t *testing.T) {{ helper(); helper() }}"
        for index in range(30)
    )
    _fixture(tmp_path, {
        "widget.go": "package demo\nfunc Widget() {}\n",
        "widget_test.go": (
            'package demo\nimport "testing"\nfunc helper() { Widget() }\n'
            + tests + "\n"
        ),
    })
    _build(tmp_path)

    names = {row["name"] for row in _query(tmp_path, "tests_for", "Widget")["results"]}
    assert names == {f"TestCase{index}" for index in range(30)}


def test_go_dot_import_resolves_a_local_module_without_a_dot(tmp_path):
    _fixture(tmp_path, {
        "run.go": 'package demo\nimport . "demo/util"\nfunc Run() { Shared() }\n',
        "util/util.go": "package util\nfunc Shared() {}\n",
    })
    _write(tmp_path, "go.mod", "module demo\n\ngo 1.23\n")
    _build(tmp_path)

    target = _qualified(tmp_path, "util/util.go", "Shared")
    assert {row["name"] for row in _query(tmp_path, "callers_of", target)["results"]} == {
        "Run",
    }


@pytest.mark.parametrize(("body", "linux", "windows", "target_name"), [
    ("platformInit()", "func platformInit() {}", "var platformInit = func() {}", "platformInit"),
    ("_ = RawMessage(nil)", "type RawMessage []byte", "type RawMessage = []byte", "RawMessage"),
])
def test_go_platform_alternative_keeps_the_only_indexed_callable(
    body, linux, windows, target_name, tmp_path,
):
    _fixture(tmp_path, {
        "run.go": f"package demo\nfunc Run() {{ {body} }}\n",
        "init_linux.go": f"package demo\n{linux}\n",
        "init_windows.go": f"package demo\n{windows}\n",
    })
    _build(tmp_path)

    target = _qualified(tmp_path, "init_linux.go", target_name)
    assert _query(tmp_path, "callees_of", "Run")["results"][0]["resolution"] == "ambiguous"
    assert {row["name"] for row in _query(tmp_path, "callers_of", target)["results"]} == {
        "Run",
    }


@pytest.mark.parametrize(("file", "prefix"), [
    ("_old.go", ""),
    (".old.go", ""),
    ("gen.go", "//go:build ignore\n\n"),
    ("legacy.go", "// +build ignore\n\n"),
])
def test_go_ignored_file_does_not_create_a_package_binding(file, prefix, tmp_path):
    _fixture(tmp_path, {
        "run.go": "package demo\nfunc Run() { Helper() }\n",
        "helper.go": "package demo\nfunc Helper() {}\n",
        file: prefix + "package demo\nfunc Helper() {}\n",
    })
    _build(tmp_path)

    assert _call_targets(tmp_path, "Run") == [_qualified(tmp_path, "helper.go", "Helper")]


def test_go_ignored_file_keeps_calls_to_its_own_functions(tmp_path):
    _fixture(tmp_path, {
        "gen.go": "//go:build ignore\n\npackage main\nfunc main() { helper() }\n"
        "func helper() {}\n",
    })
    _build(tmp_path)

    result = _query(tmp_path, "callees_of", _qualified(tmp_path, "gen.go", "main"))
    assert [node["qualified_name"] for node in result["results"]] == [
        _qualified(tmp_path, "gen.go", "helper"),
    ]


def test_go_ignore_line_in_a_crlf_file_is_still_ignored(tmp_path):
    _fixture(tmp_path, {
        "run.go": "package demo\nfunc Run() { Helper() }\n",
        "helper.go": "package demo\nfunc Helper() {}\n",
    })
    (tmp_path / "gen.go").write_bytes(
        b"//go:build ignore\r\n\r\npackage demo\r\nfunc Helper() {}\r\n",
    )
    _build(tmp_path)

    assert _call_targets(tmp_path, "Run") == [_qualified(tmp_path, "helper.go", "Helper")]


def test_go_bare_result_type_does_not_shadow_a_package_function(tmp_path):
    _fixture(tmp_path, {
        "run.go": 'package demo\nimport "example.com/demo/pkg"\n'
        "func Run() *pkg.Helper { Helper(); return nil }\n",
        "helper.go": "package demo\nfunc Helper() {}\n",
        "pkg/pkg.go": "package pkg\ntype Helper struct{}\n",
    })
    _build(tmp_path)

    assert _call_targets(tmp_path, "Run") == [_qualified(tmp_path, "helper.go", "Helper")]


def test_go_platform_callers_survive_more_than_twenty_variants(tmp_path):
    platforms = [
        "aix", "android", "darwin", "dragonfly", "freebsd", "hurd", "illumos", "ios",
        "js", "linux", "netbsd", "openbsd", "plan9", "solaris", "wasip1", "windows",
        "zos", "386", "amd64", "arm", "arm64",
    ]
    files = {"run.go": "package demo\nfunc Run() { platformInit() }\n"}
    files.update({
        f"init_{platform}.go": "package demo\nfunc platformInit() {}\n"
        for platform in platforms
    })
    _fixture(tmp_path, files)
    _build(tmp_path)

    for platform in platforms:
        target = _qualified(tmp_path, f"init_{platform}.go", "platformInit")
        callers = _query(tmp_path, "callers_of", target)["results"]
        assert [row["name"] for row in callers] == ["Run"], platform


def test_go_caller_routes_count_callers_not_call_sites(tmp_path):
    _fixture(tmp_path, {
        "helper.go": "package demo\nfunc helper() {}\n",
        "run.go": "package demo\nfunc A() { helper(); helper() }\n"
        "func B() { helper(); helper() }\nfunc C() { helper(); helper() }\n",
        "run_test.go": 'package demo\nimport "testing"\nfunc TestA(t *testing.T) { A() }\n',
    })
    _build(tmp_path)

    helper = _qualified(tmp_path, "helper.go", "helper")
    with GraphStore(get_db_path(tmp_path)) as store:
        # Six call sites, three callers: within a limit of three callers.
        routes = store.get_caller_test_routes([helper], max_callers_per_node=3)
    assert routes[helper]["via"] == _qualified(tmp_path, "run.go", "A")


def test_go_ignore_in_a_compound_build_tag_keeps_the_variant(tmp_path):
    _fixture(tmp_path, {
        "run.go": "package demo\nfunc Run() { Helper() }\n",
        "helper.go": "//go:build ignore || linux\n\npackage demo\nfunc Helper() {}\n",
    })
    _build(tmp_path)

    assert _call_targets(tmp_path, "Run") == [_qualified(tmp_path, "helper.go", "Helper")]


def test_go_conversion_to_a_local_type_keeps_the_same_file_edge(tmp_path):
    _fixture(tmp_path, {
        "kind_test.go": (
            'package demo\nimport "testing"\n'
            'func TestByteKind(t *testing.T) { type byteKind []byte; _ = byteKind("hi") }\n'
        ),
        "shadow.go": "package demo\nfunc byteKind(string) {}\n",
    })
    _build(tmp_path)

    targets = _call_targets(tmp_path, "TestByteKind")
    assert _qualified(tmp_path, "kind_test.go", "byteKind") in targets
    assert _qualified(tmp_path, "shadow.go", "byteKind") not in targets


def test_go_std_module_dot_import_from_its_external_test(tmp_path):
    _fixture(tmp_path, {
        "src/math/math.go": "package math\nfunc Shared() {}\n",
        "src/math/math_test.go": (
            'package math_test\nimport . "math"\nfunc Check() { Shared() }\n'
        ),
        "src/other/other.go": (
            'package other\nimport . "math"\nfunc Unrelated() { Shared() }\n'
        ),
    })
    _write(tmp_path, "src/go.mod", "module std\n\ngo 1.23\n")
    _build(tmp_path)

    target = _qualified(tmp_path, "src/math/math.go", "Shared")
    assert {row["name"] for row in _query(tmp_path, "callers_of", target)["results"]} == {
        "Check",
    }


def test_go_external_test_dot_import_sees_its_own_package_test_helpers(tmp_path):
    # Go builds an external test against its package with that package's
    # _test.go files, so export_test.go helpers are in scope. A package in
    # another folder never sees them.
    _fixture(tmp_path, {
        "demo.go": "package demo\nfunc Real() {}\n",
        "export_test.go": "package demo\nfunc Exported() { Real() }\n",
        "demo_test.go": (
            'package demo_test\nimport (\n"testing"\n. "example.com/demo"\n)\n'
            "func TestX(t *testing.T) { Exported(); Real() }\n"
        ),
        "other/other_test.go": (
            'package other_test\nimport (\n"testing"\n. "example.com/demo"\n)\n'
            "func TestOther(t *testing.T) { Exported(); Real() }\n"
        ),
    })
    _build(tmp_path)

    exported = _qualified(tmp_path, "export_test.go", "Exported")
    real = _qualified(tmp_path, "demo.go", "Real")
    assert set(_call_targets(tmp_path, "TestX")) == {exported, real}
    assert set(_call_targets(tmp_path, "TestOther")) == {"Exported", real}
    assert {row["name"] for row in _query(tmp_path, "callers_of", exported)["results"]} == {
        "TestX",
    }


def test_go_stdlib_dot_import_does_not_infer_a_local_directory(tmp_path):
    _fixture(tmp_path, {
        "math/math.go": "package math\nfunc Shared() {}\n",
        "math/math_test.go": (
            'package math_test\nimport . "math"\nfunc Check() { Shared() }\n'
        ),
    })
    _build(tmp_path)

    assert _call_targets(tmp_path, "Check") == ["Shared"]


def test_go_local_type_does_not_bind_when_shadowed_by_a_variable(tmp_path):
    _fixture(tmp_path, {
        "kind.go": (
            "package demo\n"
            "func Check() {\n"
            "    type Kind string\n"
            '    _ = Kind("a")\n'
            "    { Kind := func() {}; Kind() }\n"
            "}\n"
        ),
        "shadow.go": "package demo\nfunc Kind() {}\n",
    })
    _build(tmp_path)

    assert set(_call_targets(tmp_path, "Check")) == {
        "Kind", _qualified(tmp_path, "kind.go", "Kind"),
    }
