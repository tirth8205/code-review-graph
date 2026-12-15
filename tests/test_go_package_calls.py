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
        ("func Check() { type Helper string; _ = Helper(\"abc\") }", "Check"),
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


def test_same_file_go_function_loses_resolution_when_a_duplicate_appears(tmp_path):
    _fixture(tmp_path, {
        "check.go": "package demo\nfunc Check() { Helper() }\nfunc Helper() {}\n",
        "other.go": "package demo\nfunc Helper() {}\n",
    })
    _build(tmp_path)
    assert _call_targets(tmp_path, "Check") == ["Helper"]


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
        "run.go": "package demo\nfunc Run() { platformInit() }\n",
        "init_linux.go": "package demo\nfunc platformInit() {}\n",
        "init_windows.go": "package demo\nfunc platformInit() {}\n",
    })
    _build(tmp_path)

    call = _query(tmp_path, "callees_of", "Run")["results"][0]
    assert call["resolution"] == "ambiguous"
    for filename in ("init_linux.go", "init_windows.go"):
        target = _qualified(tmp_path, filename, "platformInit")
        assert {r["name"] for r in _query(tmp_path, "callers_of", target)["results"]} == {"Run"}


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
