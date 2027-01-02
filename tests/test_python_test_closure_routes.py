"""Real Python parser witnesses for test -> called closure -> production routes (PR #1450).

Cases parse synthetic Python files or build a repository through ``full_build``
and the bare-call resolution the CLI runs, then check identities, stored edges,
and public route consumers. A direct call stays direct; a closure a test calls
is an indirect route; an uncalled closure, a same-named function in another
module, and a same-named closure under another test are not routes.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_review_graph import parser_epoch
from code_review_graph.changes import analyze_changes, risk_signals
from code_review_graph.graph import GraphStore, qualified_name_of
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _qn(path: Path, name: str) -> str:
    return f"{path.as_posix()}::{name}"


def _build(root: Path, files: dict[str, str]) -> GraphStore:
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    for relative, source in files.items():
        _write(root / relative, source)
    subprocess.run(
        ["git", "add", "--", *files], cwd=root, check=True, capture_output=True,
    )
    graph_dir = root / ".code-review-graph"
    graph_dir.mkdir()
    store = GraphStore(graph_dir / "graph.db")
    try:
        result = full_build(root, store)
        assert result["errors"] == []
        store.resolve_bare_call_targets()
        store.resolve_bare_tested_by_sources()
        store.refresh_target_resolution()
    except BaseException:
        store.close()
        raise
    return store


def _calls(store: GraphStore, source: str) -> set[str]:
    return {
        edge.target_qualified
        for edge in store.get_edges_by_source(source)
        if edge.kind == "CALLS"
    }


def _direct_tests(store: GraphStore, production: str) -> set[str]:
    return {
        edge.target_qualified
        for edge in store.get_edges_by_source(production)
        if edge.kind == "TESTED_BY"
    }


def _gap(result: dict, name: str) -> dict:
    matches = [gap for gap in result["test_gaps"] if gap["name"] == name]
    assert len(matches) == 1, (name, result["test_gaps"])
    return matches[0]


def test_real_python_direct_call_stays_direct(tmp_path: Path):
    widget = tmp_path / "widget.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "direct_target")
    control = _qn(widget, "control_target")
    test = _qn(spec, "test_direct")
    with _build(
        tmp_path,
        {
            "widget.py": (
                "def direct_target():\n"
                "    return 1\n"
                "\n"
                "\n"
                "def control_target():\n"
                "    return 2\n"
            ),
            "tests/test_widget.py": (
                "from widget import direct_target\n"
                "\n"
                "\n"
                "def test_direct():\n"
                "    direct_target()\n"
            ),
        },
    ) as store:
        assert store.get_node(test).kind == "Test"
        assert store.get_node(target).kind == "Function"
        assert _calls(store, test) == {target}
        assert _direct_tests(store, target) == {test}
        assert _direct_tests(store, control) == set()

        found = store.get_transitive_tests(target)
        assert [(row["qualified_name"], row["indirect"]) for row in found] == [
            (test, False),
        ]
        assert store.get_caller_test_routes([target])[target] == {
            "via": test,
            "depth": 1,
            "tests": [test],
        }

        result = analyze_changes(
            store, changed_files=[widget.as_posix()], repo_root=str(tmp_path),
        )
        assert {gap["name"] for gap in result["test_gaps"]} == {"control_target"}
        assert _gap(result, "control_target")["coverage"] == "none"
        direct_tests = risk_signals(store, store.get_node(target))["tests"]
        control_tests = risk_signals(store, store.get_node(control))["tests"]
        assert direct_tests["count"] == 1
        assert control_tests["count"] == 0
        assert direct_tests["score"] < control_tests["score"]
        assert control_tests["score"] - direct_tests["score"] == pytest.approx(0.05)


def test_real_python_called_closure_is_an_indirect_route(tmp_path: Path):
    widget = tmp_path / "widget.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "closure_target")
    control = _qn(widget, "control_target")
    test = _qn(spec, "test_closure")
    closure = _qn(spec, "call_closure_target")
    with _build(
        tmp_path,
        {
            "widget.py": (
                "def closure_target():\n"
                "    return 1\n"
                "\n"
                "\n"
                "def control_target():\n"
                "    return 2\n"
            ),
            "tests/test_widget.py": (
                "from widget import closure_target, control_target\n"
                "\n"
                "\n"
                "def test_closure():\n"
                "    def call_closure_target():\n"
                "        closure_target()\n"
                "    call_closure_target()\n"
                "\n"
                "\n"
                "def test_control_shape():\n"
                "    def call_control_target():\n"
                "        control_target()\n"
                "    assert True\n"
            ),
        },
    ) as store:
        closure_node = store.get_node(closure)
        assert closure_node is not None
        assert closure_node.kind == "Function"
        assert closure_node.is_test is True
        assert _calls(store, closure) == {target}
        assert _calls(store, test) == {closure}
        assert _direct_tests(store, target) == set()
        assert _direct_tests(store, control) == set()

        found = store.get_transitive_tests(target)
        assert [(row["qualified_name"], row["indirect"]) for row in found] == [
            (test, True),
        ]
        assert store.get_caller_test_routes([target])[target] == {
            "via": test,
            "depth": 2,
            "tests": [test],
        }
        assert store.get_caller_test_routes([control]) == {}

        result = analyze_changes(
            store, changed_files=[widget.as_posix()], repo_root=str(tmp_path),
        )
        gap = _gap(result, "closure_target")
        assert gap["coverage"] == "indirect"
        assert gap["covered_via"] == test
        assert gap["covered_depth"] == 2
        assert gap["covered_by"] == [test]
        assert _gap(result, "control_target")["coverage"] == "none"
        target_tests = risk_signals(store, store.get_node(target))["tests"]
        control_tests = risk_signals(store, store.get_node(control))["tests"]
        assert target_tests["count"] == 0
        assert target_tests == control_tests
        assert target_tests["score"] == pytest.approx(0.30)


def test_real_python_uncalled_closure_is_not_a_route(tmp_path: Path):
    widget = tmp_path / "widget.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "uncalled_target")
    test = _qn(spec, "test_uncalled")
    closure = _qn(spec, "never_called")
    with _build(
        tmp_path,
        {
            "widget.py": "def uncalled_target():\n    return 1\n",
            "tests/test_widget.py": (
                "from widget import uncalled_target\n"
                "\n"
                "\n"
                "def test_uncalled():\n"
                "    def never_called():\n"
                "        uncalled_target()\n"
                "    assert True\n"
            ),
        },
    ) as store:
        assert store.get_node(closure).is_test is True
        assert _calls(store, closure) == {target}
        assert _calls(store, test) == set()
        assert _direct_tests(store, target) == set()
        assert store.get_transitive_tests(target) == []
        assert store.get_caller_test_routes([target]) == {}

        result = analyze_changes(
            store, changed_files=[widget.as_posix()], repo_root=str(tmp_path),
        )
        assert _gap(result, "uncalled_target")["coverage"] == "none"


def test_real_python_same_named_function_in_another_module_is_not_a_route(
    tmp_path: Path,
):
    widget = tmp_path / "widget.py"
    other = tmp_path / "other.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "render")
    lookalike = _qn(other, "render")
    test = _qn(spec, "test_render")
    closure = _qn(spec, "call_render")
    with _build(
        tmp_path,
        {
            "widget.py": "def render():\n    return 'widget'\n",
            "other.py": "def render():\n    return 'other'\n",
            "tests/test_widget.py": (
                "from widget import render\n"
                "\n"
                "\n"
                "def test_render():\n"
                "    def call_render():\n"
                "        render()\n"
                "    call_render()\n"
            ),
        },
    ) as store:
        assert _calls(store, closure) == {target}
        assert _calls(store, test) == {closure}
        assert not [
            edge
            for edge in store.get_edges_by_target(lookalike)
            if edge.kind in ("CALLS", "TESTED_BY")
        ]
        assert _direct_tests(store, lookalike) == set()
        assert store.get_transitive_tests(lookalike) == []
        assert store.get_caller_test_routes([lookalike]) == {}
        assert store.get_caller_test_routes([target])[target] == {
            "via": test,
            "depth": 2,
            "tests": [test],
        }


def test_real_python_same_named_closures_in_two_tests_keep_their_own_route(
    tmp_path: Path,
):
    widget = tmp_path / "widget.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "reached")
    called_test = _qn(spec, "test_reached")
    spared_test = _qn(spec, "test_spared")
    with _build(
        tmp_path,
        {
            "widget.py": "def reached():\n    return 1\n",
            "tests/test_widget.py": (
                "from widget import reached\n"
                "\n"
                "\n"
                "def test_reached():\n"
                "    def helper():\n"
                "        reached()\n"
                "    helper()\n"
                "\n"
                "\n"
                "def test_spared():\n"
                "    def helper():\n"
                "        reached()\n"
                "    assert True\n"
            ),
        },
    ) as store:
        helpers = [
            node
            for node in store.get_nodes_by_file(spec.as_posix())
            if node.name == "helper"
        ]
        assert len(helpers) == 2
        assert len({node.qualified_name for node in helpers}) == 2
        reached_node = store.get_node(called_test)
        spared_node = store.get_node(spared_test)
        for helper in helpers:
            enclosing = (
                reached_node
                if reached_node.line_start <= helper.line_start <= reached_node.line_end
                else spared_node
            )
            assert (
                enclosing.line_start
                <= helper.line_start
                <= helper.line_end
                <= enclosing.line_end
            )
            assert helper.is_test is True
            assert _calls(store, helper.qualified_name) == {target}

        called_targets = _calls(store, called_test)
        assert len(called_targets) == 1
        bound_helper = next(iter(called_targets))
        helper_by_qn = {node.qualified_name: node for node in helpers}
        assert bound_helper in helper_by_qn
        assert reached_node.line_start <= helper_by_qn[bound_helper].line_start
        assert helper_by_qn[bound_helper].line_end <= reached_node.line_end
        assert _calls(store, spared_test) == set()

        assert store.get_caller_test_routes([target])[target] == {
            "via": called_test,
            "depth": 2,
            "tests": [called_test],
        }
        found = store.get_transitive_tests(target)
        assert [(row["qualified_name"], row["indirect"]) for row in found] == [
            (called_test, True),
        ]
        deep = store.get_transitive_tests(target, max_depth=8)
        assert spared_test not in {row["qualified_name"] for row in deep}


@pytest.mark.parametrize("called_first", [True, False])
def test_real_python_same_named_closures_in_class_methods_keep_their_own_route(
    tmp_path: Path, called_first: bool,
):
    widget = tmp_path / "widget.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "reached")
    called_test = _qn(spec, "TestWidget.test_reached")
    spared_test = _qn(spec, "TestWidget.test_spared")
    called_method = (
        "    def test_reached(self):\n"
        "        def helper():\n"
        "            reached()\n"
        "        helper()\n"
    )
    spared_method = (
        "    def test_spared(self):\n"
        "        def helper():\n"
        "            reached()\n"
        "        assert True\n"
    )
    methods = (
        called_method + "\n" + spared_method
        if called_first
        else spared_method + "\n" + called_method
    )
    with _build(
        tmp_path,
        {
            "widget.py": "def reached():\n    return 1\n",
            "tests/test_widget.py": (
                "from widget import reached\n"
                "\n"
                "\n"
                "class TestWidget:\n"
                + methods
            ),
        },
    ) as store:
        helpers = [
            node
            for node in store.get_nodes_by_file(spec.as_posix())
            if node.name == "helper"
        ]
        assert len(helpers) == 2
        assert len({node.qualified_name for node in helpers}) == 2
        called_node = store.get_node(called_test)
        spared_node = store.get_node(spared_test)
        assert called_node is not None
        assert spared_node is not None
        helper_by_qn = {node.qualified_name: node for node in helpers}
        for helper in helpers:
            enclosing = (
                called_node
                if called_node.line_start <= helper.line_start <= called_node.line_end
                else spared_node
            )
            assert (
                enclosing.line_start
                <= helper.line_start
                <= helper.line_end
                <= enclosing.line_end
            )
            assert helper.is_test is True
            assert _calls(store, helper.qualified_name) == {target}

        called_targets = _calls(store, called_test)
        assert len(called_targets) == 1
        bound_helper = next(iter(called_targets))
        assert bound_helper in helper_by_qn
        assert called_node.line_start <= helper_by_qn[bound_helper].line_start
        assert helper_by_qn[bound_helper].line_end <= called_node.line_end
        assert _calls(store, spared_test) == set()

        assert store.get_caller_test_routes([target])[target] == {
            "via": called_test,
            "depth": 2,
            "tests": [called_test],
        }
        found = store.get_transitive_tests(target)
        assert [(row["qualified_name"], row["indirect"]) for row in found] == [
            (called_test, True),
        ]
        deep = store.get_transitive_tests(target, max_depth=8)
        assert spared_test not in {row["qualified_name"] for row in deep}


@pytest.mark.parametrize("a_first", [True, False])
def test_real_python_distinct_class_helpers_keep_the_called_route(
    tmp_path: Path, a_first: bool,
):
    widget = tmp_path / "widget.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "reached")
    test_a = _qn(spec, "TestA.test_reached")
    test_b = _qn(spec, "TestB.test_other")
    helper_a = _qn(spec, "TestA.helper")
    helper_b = _qn(spec, "TestB.helper")
    class_a = (
        "class TestA:\n"
        "    def test_reached(self):\n"
        "        def helper():\n"
        "            reached()\n"
        "        helper()\n"
    )
    class_b = (
        "class TestB:\n"
        "    def test_other(self):\n"
        "        def helper():\n"
        "            return 1\n"
        "        helper()\n"
    )
    classes = (
        class_a + "\n\n" + class_b
        if a_first
        else class_b + "\n\n" + class_a
    )
    with _build(
        tmp_path,
        {
            "widget.py": "def reached():\n    return 1\n",
            "tests/test_widget.py": (
                "from widget import reached\n"
                "\n\n"
                + classes
            ),
        },
    ) as store:
        node_a = store.get_node(test_a)
        node_b = store.get_node(test_b)
        helper_node_a = store.get_node(helper_a)
        helper_node_b = store.get_node(helper_b)
        assert node_a is not None and node_b is not None
        assert helper_node_a is not None and helper_node_b is not None
        assert helper_node_a.line_start >= node_a.line_start
        assert helper_node_a.line_end <= node_a.line_end
        assert helper_node_b.line_start >= node_b.line_start
        assert helper_node_b.line_end <= node_b.line_end
        assert _calls(store, test_a) == {helper_a}
        assert _calls(store, test_b) == {helper_b}
        assert _calls(store, helper_a) == {target}
        assert _calls(store, helper_b) == set()

        assert store.get_caller_test_routes([target])[target] == {
            "via": test_a,
            "depth": 2,
            "tests": [test_a],
        }
        found = store.get_transitive_tests(target)
        assert [(row["qualified_name"], row["indirect"]) for row in found] == [
            (test_a, True),
        ]
        deep = store.get_transitive_tests(target, max_depth=8)
        assert test_b not in {row["qualified_name"] for row in deep}


def test_function_local_import_resolves_even_with_sibling_closure_name(
    tmp_path: Path,
):
    widget = tmp_path / "widget.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "reached")
    test = _qn(spec, "test_imported")
    closure = _qn(spec, "helper")
    with _build(
        tmp_path,
        {
            "widget.py": "def reached():\n    return 1\n",
            "tests/test_widget.py": (
                "def owner():\n"
                "    def helper():\n"
                "        return 0\n"
                "    return 1\n\n"
                "def test_imported():\n"
                "    from widget import reached as helper\n"
                "    helper()\n"
            ),
        },
    ) as store:
        # The later resolver must use the imported helper, not this sibling closure.
        assert store.get_node(closure) is not None
        assert _calls(store, test) == {target}
        assert _direct_tests(store, target) == {test}
        assert store.get_caller_test_routes([target])[target] == {
            "via": test, "depth": 1, "tests": [test],
        }


@pytest.mark.parametrize("binding", ["value", "parameter", "import"])
def test_local_value_shadow_does_not_reference_same_named_closure(
    tmp_path: Path, binding: str,
):
    module = tmp_path / "models.py"
    statements = {
        "value": "        callback = object()\n",
        "parameter": "",
        "import": "        from widgets import reached as callback\n",
    }
    parameters = "callback" if binding == "parameter" else ""
    _write(tmp_path / "widgets.py", "def reached():\n    return 1\n")
    source = (
        "def outer():\n"
        "    def callback():\n"
        "        return 1\n"
        f"    def inner({parameters}):\n"
        + statements[binding]
        + "        run(callback)\n"
        "    return inner\n\n"
        "def other():\n"
        "    def callback():\n"
        "        return 2\n"
        "    return None\n"
    )
    _write(module, source)

    _, edges = CodeParser(repo_root=tmp_path).parse_file(module)

    references = {
        edge.target for edge in edges
        if edge.kind == "REFERENCES" and edge.source == _qn(module, "inner")
    }
    expected = {_qn(tmp_path / "widgets.py", "reached")} if binding == "import" else set()
    assert references == expected


def test_nested_class_closure_parent_matches_enclosing_method_identity(
    tmp_path: Path,
):
    module = tmp_path / "models.py"
    source = (
        "class Outer:\n"
        "    class Inner:\n"
        "        def test_a(self):\n"
        "            def helper():\n"
        "                return 1\n"
        "            helper()\n"
        "        def test_b(self):\n"
        "            def helper():\n"
        "                return 2\n"
        "            helper()\n"
    )
    _write(module, source)
    nodes, edges = CodeParser(repo_root=tmp_path).parse_file(module)
    qnames = {qualified_name_of(node) for node in nodes}
    test_a = _qn(module, "Inner.test_a")
    test_b = _qn(module, "Inner.test_b")
    helper_a = _qn(module, "Inner.test_a.helper")
    helper_b = _qn(module, "Inner.test_b.helper")

    assert test_a in qnames and test_b in qnames
    assert helper_a in qnames and helper_b in qnames
    assert any(
        edge.kind == "CONTAINS" and edge.source == test_a and edge.target == helper_a
        for edge in edges
    )
    assert any(
        edge.kind == "CONTAINS" and edge.source == test_b and edge.target == helper_b
        for edge in edges
    )
    assert {edge.target for edge in edges if edge.kind == "CALLS" and edge.source == test_a} == {
        helper_a,
    }
    assert {edge.target for edge in edges if edge.kind == "CALLS" and edge.source == test_b} == {
        helper_b,
    }


@pytest.mark.parametrize("other_definition", ["method", "closure"])
def test_class_body_method_value_wins_over_other_same_named_definition(
    tmp_path: Path, other_definition: str,
):
    definitions = {
        "method": (
            "class Other:\n"
            "    def callback(self):\n"
            "        return 0\n\n"
        ),
        "closure": (
            "def outer():\n"
            "    def callback():\n"
            "        return 0\n"
            "    return 1\n\n"
        ),
    }
    source = _write(
        tmp_path / "models.py",
        definitions[other_definition]
        + "class Handler:\n"
        "    def callback(self):\n"
        "        return 1\n"
        "    handlers = [callback]\n",
    )
    _, edges = CodeParser(repo_root=tmp_path).parse_file(source)
    references = [edge for edge in edges if edge.kind == "REFERENCES"]
    assert [(edge.source, edge.target) for edge in references] == [
        (source.as_posix(), _qn(source, "Handler.callback")),
    ]
    assert references[0].line == len(source.read_text(encoding="utf-8").splitlines())


def test_existing_epoch_two_graph_requests_reparse_for_closure_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("CRG_REPARSE_MAX_SECONDS", "30")
    with _build(tmp_path, {"worker.py": "def worker():\n    return 1\n"}) as store:
        assert parser_epoch.check_store(store).state == parser_epoch.CURRENT
        store.set_metadata(parser_epoch.EPOCH_KEY, "2")
        check = parser_epoch.check_store(store)
        assert check.state == parser_epoch.OUTDATED
        assert check.action == parser_epoch.ACTION_UPDATE
        assert check.changed == ("epoch",)


def test_decorated_same_named_closures_keep_function_value_targets(tmp_path: Path):
    source = tmp_path / "worker.py"
    _write(
        source,
        "def first():\n"
        "    @trace\n"
        "    def callback():\n"
        "        return 1\n"
        "    run(callback)\n\n"
        "def second():\n"
        "    @trace\n"
        "    def callback():\n"
        "        return 2\n"
        "    run(callback)\n",
    )
    _, edges = CodeParser(repo_root=tmp_path).parse_file(source)
    assert {(edge.source, edge.target) for edge in edges if edge.kind == "REFERENCES"} == {
        (_qn(source, "first"), _qn(source, "first.callback")),
        (_qn(source, "second"), _qn(source, "second.callback")),
    }


@pytest.mark.parametrize("module_binding", [True, False])
def test_closure_name_does_not_replace_module_or_local_value_binding(
    tmp_path: Path, module_binding: bool,
):
    source = tmp_path / "worker.py"
    module_definition = "def helper():\n    return 3\n\n" if module_binding else ""
    local_definition = "" if module_binding else "    helper = lambda: 4\n"
    _write(
        source,
        module_definition
        + "def owner():\n"
        "    def helper():\n"
        "        return 1\n"
        "    return 0\n\n"
        "def user():\n"
        + local_definition
        + "    helper()\n",
    )
    nodes, edges = CodeParser(repo_root=tmp_path).parse_file(source)
    assert _qn(source, "helper") in {qualified_name_of(node) for node in nodes}
    calls = [edge for edge in edges if edge.kind == "CALLS" and edge.source == _qn(source, "user")]
    assert len(calls) == 1
    if module_binding:
        assert calls[0].target == _qn(source, "helper")
    else:
        assert calls[0].target == "helper"
        assert calls[0].extra["shadowed_bare_call"] == "value"
        assert calls[0].extra["unresolved_targets"] == []


def test_real_python_invisible_sibling_closure_call_stays_unresolved(
    tmp_path: Path,
):
    widget = tmp_path / "widget.py"
    spec = tmp_path / "tests" / "test_widget.py"
    target = _qn(widget, "reached")
    owner_test = _qn(spec, "test_owner")
    sibling_test = _qn(spec, "test_sibling")
    helper = _qn(spec, "helper")
    with _build(
        tmp_path,
        {
            "widget.py": "def reached():\n    return 1\n",
            "tests/test_widget.py": (
                "from widget import reached\n"
                "\n\n"
                "def test_owner():\n"
                "    def helper():\n"
                "        reached()\n"
                "    assert True\n"
                "\n\n"
                "def test_sibling():\n"
                "    helper()\n"
            ),
        },
    ) as store:
        owner_node = store.get_node(owner_test)
        helper_node = store.get_node(helper)
        assert owner_node is not None
        assert helper_node is not None
        assert helper_node.is_test is True
        assert helper_node.line_start >= owner_node.line_start
        assert helper_node.line_end <= owner_node.line_end
        assert _calls(store, owner_test) == set()
        assert _calls(store, helper) == {target}

        sibling_calls = [
            edge
            for edge in store.get_edges_by_source(sibling_test)
            if edge.kind == "CALLS"
        ]
        assert len(sibling_calls) == 1
        assert sibling_calls[0].target_qualified == "helper"
        assert sibling_calls[0].extra.get("unresolved_targets") == []
        assert helper not in _calls(store, sibling_test)
        assert _direct_tests(store, target) == set()
        assert store.get_transitive_tests(target) == []
        assert store.get_caller_test_routes([target]) == {}
