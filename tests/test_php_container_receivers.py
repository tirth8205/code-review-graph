"""A class taken from the Laravel container is known like one built with ``new`` (#850).

Laravel tests rarely write ``new Service()``. They ask the service container:
``$service = app(Service::class)`` and then ``$service->run()``, or
``app(Service::class)->run()`` in one go. The class is right there in the call,
yet the graph only read ``new Service()``. So when a second imported class
also had a ``run`` method, the call stayed unpinned: ``tests_for`` gave only a
guess, the method was listed as untested, and the class itself, which nothing
seemed to call, was listed as untested too.

These lookups now type the receiver the same way ``new`` does, and the lookup
itself counts as a call to the class. ``App::make`` counts only where ``App``
means Laravel's facade, read through the file's namespace and imports (#1304,
PR #1307).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.changes import analyze_changes
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph

_COMPOSER = '{"autoload": {"psr-4": {"App\\\\": "app/"}}}\n'

_ACTION = (
    "<?php\n"
    "namespace App\\Actions;\n"
    "\n"
    "class {name}\n"
    "{{\n"
    "    public function execute(int $n): int\n"
    "    {{\n"
    "        return $n + 1;\n"
    "    }}\n"
    "}}\n"
)

_A = "app/Actions/A.php"
_B = "app/Actions/B.php"
_TEST = "tests/Feature/ActionTest.php"


_FACADE_IMPORT = "use Illuminate\\Support\\Facades\\App;\n"


def _test_file(body: str, facade_import: str = _FACADE_IMPORT) -> str:
    return (
        "<?php\n"
        "namespace Tests\\Feature;\n"
        "\n"
        "use App\\Actions\\A;\n"
        "use App\\Actions\\B;\n"
        f"{facade_import}"
        "use Tests\\TestCase;\n"
        "\n"
        "class ActionTest extends TestCase\n"
        "{\n"
        "    public function test_it_runs(): void\n"
        "    {\n"
        f"{body}"
        "    }\n"
        "}\n"
    )


def _build(tmp_path: Path, body: str, facade_import: str = _FACADE_IMPORT) -> GraphStore:
    files = {
        "composer.json": _COMPOSER,
        _A: _ACTION.format(name="A"),
        _B: _ACTION.format(name="B"),
        _TEST: _test_file(body, facade_import),
    }
    for rel, source in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir(exist_ok=True)
    store = GraphStore(graph_dir / "graph.db")
    full_build(tmp_path, store)
    run_post_processing(store)
    return store


def _tests_for(tmp_path: Path, rel: str, name: str) -> dict[str, object]:
    result = query_graph(
        "tests_for", f"{tmp_path}/{rel}::{name}", repo_root=str(tmp_path),
    )
    assert result["status"] == "ok"
    return {row["name"]: row.get("inferred_by") for row in result["results"]}


def _pinned_to(tmp_path: Path, body: str) -> tuple[dict, dict]:
    _build(tmp_path, body).close()
    return (
        _tests_for(tmp_path, _A, "A.execute"),
        _tests_for(tmp_path, _B, "B.execute"),
    )


def test_a_variable_holding_a_container_lookup_pins_the_call(tmp_path: Path) -> None:
    # The shape from the issue.
    a_rows, b_rows = _pinned_to(
        tmp_path,
        "        $completion = app(A::class);\n"
        "        $completion->execute(1);\n",
    )

    assert a_rows == {"test_it_runs": None}
    assert b_rows == {}


def test_an_inline_container_lookup_pins_the_call(tmp_path: Path) -> None:
    a_rows, b_rows = _pinned_to(
        tmp_path, "        app(B::class)->execute(2);\n",
    )

    assert a_rows == {}
    assert b_rows == {"test_it_runs": None}


def test_the_pinned_call_says_how_its_receiver_was_typed(tmp_path: Path) -> None:
    store = _build(
        tmp_path,
        "        $job = app(A::class);\n"
        "        $job->execute(1);\n"
        "        app(B::class)->execute(2);\n",
    )
    rows = store._conn.execute(
        "SELECT target_qualified, extra FROM edges "
        "WHERE kind = 'CALLS' AND target_qualified LIKE '%.execute'",
    ).fetchall()
    store.close()

    found = {
        row["target_qualified"].rsplit("/", 1)[-1]: json.loads(row["extra"])
        for row in rows
    }
    assert set(found) == {"A.php::A.execute", "B.php::B.execute"}
    for extra in found.values():
        assert extra["receiver_resolution"] == "container_receiver"
        assert "ambiguous_targets" not in extra
    assert found["A.php::A.execute"]["receiver_type"] == "A"
    assert found["B.php::B.execute"]["receiver_scope"] == "App\\Actions\\B"


@pytest.mark.parametrize("lookup", [
    "resolve(A::class)",
    "\\app(A::class)",
    "app(\\App\\Actions\\A::class)",
    "app()->make(A::class)",
    "$this->app->make(A::class)",
    "$this->app->makeWith(A::class, ['n' => 1])",
    "App::make(A::class)",
    "\\Illuminate\\Support\\Facades\\App::make(A::class)",
])
@pytest.mark.parametrize("form", ["variable", "inline"])
def test_each_container_lookup_pins_the_call(
    tmp_path: Path, lookup: str, form: str,
) -> None:
    body = (
        f"        $service = {lookup};\n        $service->execute(1);\n"
        if form == "variable"
        else f"        {lookup}->execute(1);\n"
    )

    a_rows, b_rows = _pinned_to(tmp_path, body)

    assert a_rows == {"test_it_runs": None}
    assert b_rows == {}


@pytest.mark.parametrize(("facade_import", "receiver", "pinned"), [
    ("use Local\\Factory as App;\n", "App", False),
    ("class App {}\n", "App", False),
    ("use Illuminate\\Support\\Facades\\App as Container;\n", "Container", True),
    ("use App;\n", "App", True),
    ("", "\\App", True),
])
@pytest.mark.parametrize("form", ["variable", "inline"])
def test_container_scope_resolves_the_facade(
    tmp_path: Path, facade_import: str, receiver: str, pinned: bool, form: str,
) -> None:
    lookup = f"{receiver}::make(A::class)"
    body = (
        f"        $service = {lookup};\n        $service->execute(1);\n"
        if form == "variable"
        else f"        {lookup}->execute(1);\n"
    )
    store = _build(tmp_path, body, facade_import)
    try:
        extra = [
            json.loads(row[0])
            for row in store._conn.execute("SELECT extra FROM edges WHERE kind = 'CALLS'")
            if row[0]
        ]
    finally:
        store.close()

    assert any(e.get("laravel_kind") == "container_lookup" for e in extra) is pinned
    assert any(e.get("receiver_resolution") == "container_receiver" for e in extra) is pinned


@pytest.mark.parametrize("other_import", ["use Local\\Factory as App;", ""])
@pytest.mark.parametrize("bracketed", [False, True])
def test_container_facade_imports_are_local_to_each_namespace(
    tmp_path: Path, bracketed: bool, other_import: str,
) -> None:
    # With no import of its own, ``App`` in ``Other`` is ``Other\App``: the
    # facade imported in ``Demo`` must not carry over.
    sections = [
        (
            "Demo",
            "use Illuminate\\Support\\Facades\\App;",
            "function first() { App::make(A::class); }",
        ),
        ("Other", other_import, "function second() { App::make(B::class); }"),
    ]
    lines = ["<?php"]
    for namespace, imports, function in sections:
        lines.extend([f"namespace {namespace}" + (" {" if bracketed else ";"), imports, function])
        if bracketed:
            lines.append("}")
    _, edges = CodeParser().parse_bytes(tmp_path / "sample.php", "\n".join(lines).encode())

    assert [e.line for e in edges if e.extra.get("laravel_kind") == "container_lookup"] == [4]


def test_a_make_call_without_a_class_argument_skips_the_facade_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``TextInput::make('name')`` is common, so it never walks the imports."""
    seen: list[str] = []
    original = CodeParser._php_is_container_facade

    def spy(reference_node) -> bool:
        seen.append(reference_node.text.decode())
        return original(reference_node)

    monkeypatch.setattr(CodeParser, "_php_is_container_facade", staticmethod(spy))
    source = (
        "<?php\nnamespace Demo;\nuse Illuminate\\Support\\Facades\\App;\n"
        "function form() { TextInput::make('name'); App::make('key'); }\n"
        "function run() { \\App::make(A::class); }\n"
    )
    _, edges = CodeParser().parse_bytes(tmp_path / "sample.php", source.encode())

    assert seen and set(seen) == {"\\App"}
    assert [e.line for e in edges if e.extra.get("laravel_kind") == "container_lookup"] == [5]


@pytest.mark.parametrize("body", [
    "        app('actions.a')->execute(1);\n",
    "        $service = app('actions.a');\n        $service->execute(1);\n",
    "        app()->execute(1);\n",
    "        app(static::class)->execute(1);\n",
    "        app($name)->execute(1);\n",
    # ``make`` on something other than the container is not a lookup.
    "        $this->factory->make(A::class)->execute(1);\n",
    "        $service = $this->factory->make(A::class);\n        $service->execute(1);\n",
    "        app('cache')->make(A::class)->execute(1);\n",
    "        Other::make(A::class)->execute(1);\n",
    "        $service = Other::make(A::class);\n        $service->execute(1);\n",
])
def test_a_lookup_that_names_no_class_pins_nothing(
    tmp_path: Path, body: str,
) -> None:
    a_rows, b_rows = _pinned_to(tmp_path, body)

    # Still a guess for both: nothing says which ``execute`` runs.
    assert a_rows == {"test_it_runs": "ambiguous_call"}
    assert b_rows == {"test_it_runs": "ambiguous_call"}


def test_a_variable_assigned_again_is_not_pinned(tmp_path: Path) -> None:
    a_rows, b_rows = _pinned_to(
        tmp_path,
        "        $service = app(A::class);\n"
        "        $service = $this->other;\n"
        "        $service->execute(1);\n",
    )

    # The later assignment replaces what ``$service`` held, so the call stays
    # a guess. As with ``new A()``, a class the test takes on a line of its
    # own makes A the guess and not B.
    assert a_rows == {"test_it_runs": "ambiguous_call"}
    assert b_rows == {}


@pytest.mark.parametrize("body", [
    "        $service = app(A::class);\n"
    "        if ($this->flag) {\n"
    "            $service = app(B::class);\n"
    "        }\n"
    "        $service->execute(1);\n",
    "        $service = app(A::class);\n"
    "        while ($this->flag) {\n"
    "            if ($this->other) {\n"
    "                $service = $this->other;\n"
    "            }\n"
    "        }\n"
    "        $service->execute(1);\n",
    "        $service = app(A::class);\n"
    "        foreach ($this->services as $service) {\n"
    "        }\n"
    "        $service->execute(1);\n",
    "        $service = app(A::class);\n"
    "        foreach ($this->services as $name => $service) {\n"
    "            $service->execute(1);\n"
    "        }\n",
], ids=["if", "nested-blocks", "foreach", "foreach-body"])
def test_a_variable_set_again_in_a_block_is_not_pinned(
    tmp_path: Path, body: str,
) -> None:
    a_rows, b_rows = _pinned_to(tmp_path, body)

    # PHP has no block scope, so after the block ``$service`` may hold either
    # value. The call stays a guess rather than a confident link to ``A``.
    assert a_rows == {"test_it_runs": "ambiguous_call"}
    if "app(B::class)" in body:
        assert b_rows == {"test_it_runs": "ambiguous_call"}
    else:
        assert b_rows == {}


def test_a_variable_used_in_a_block_keeps_its_class(tmp_path: Path) -> None:
    a_rows, b_rows = _pinned_to(
        tmp_path,
        "        $service = app(A::class);\n"
        "        if ($this->flag) {\n"
        "            $service->execute(1);\n"
        "        }\n",
    )

    assert a_rows == {"test_it_runs": None}
    assert b_rows == {}


def test_two_lookups_on_one_line_pin_nothing(tmp_path: Path) -> None:
    a_rows, b_rows = _pinned_to(
        tmp_path,
        "        app(A::class)->execute(1) + app(B::class)->execute(2);\n",
    )

    # The two calls share a line and a method name, so the graph cannot tell
    # which receiver each one had; it pins neither rather than guess.
    assert a_rows == {"test_it_runs": "ambiguous_call"}
    assert b_rows == {"test_it_runs": "ambiguous_call"}


def test_a_container_lookup_counts_as_a_call_to_the_class(tmp_path: Path) -> None:
    store = _build(
        tmp_path,
        "        $service = app(A::class);\n"
        "        $service->execute(1);\n",
    )
    rows = store._conn.execute(
        "SELECT extra FROM edges WHERE kind = 'CALLS' AND target_qualified = ?",
        (f"{tmp_path}/{_A}::A",),
    ).fetchall()
    store.close()

    assert [
        (extra["framework"], extra["laravel_kind"])
        for extra in (json.loads(row["extra"]) for row in rows)
    ] == [("laravel", "container_lookup")]
    # A direct row, not a guess. (``ActionTest`` is also named for the
    # class by the file-name rule; that row is not what this checks.)
    assert _tests_for(tmp_path, _A, "A").get("test_it_runs", "missing") is None


def test_a_class_taken_from_the_container_is_not_a_test_gap(tmp_path: Path) -> None:
    store = _build(
        tmp_path,
        "        $service = app(A::class);\n"
        "        $service->execute(1);\n",
    )
    path = str(tmp_path / _A)

    result = analyze_changes(store, [path], {path: [(1, 10)]})
    store.close()

    gaps = {gap["name"] for gap in result["test_gaps"]}
    assert "A" not in gaps
    assert "execute" not in gaps


def _build_with_extra(
    tmp_path: Path,
    body: str,
    extra_files: dict[str, str],
    facade_import: str = _FACADE_IMPORT,
) -> GraphStore:
    files = {
        "composer.json": _COMPOSER,
        _A: _ACTION.format(name="A"),
        _B: _ACTION.format(name="B"),
        _TEST: _test_file(body, facade_import),
        **extra_files,
    }
    for rel, source in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir(exist_ok=True)
    store = GraphStore(graph_dir / "graph.db")
    full_build(tmp_path, store)
    run_post_processing(store)
    return store


def _container_edge_flags(store: GraphStore) -> tuple[bool, bool]:
    call_extras = [
        json.loads(row[0])
        for row in store._conn.execute("SELECT extra FROM edges WHERE kind = 'CALLS'")
        if row[0]
    ]
    has_lookup = any(e.get("laravel_kind") == "container_lookup" for e in call_extras)
    has_receiver = any(e.get("receiver_resolution") == "container_receiver" for e in call_extras)
    return has_lookup, has_receiver


def _has_lookup_tested_by(store: GraphStore) -> bool:
    tb_extras = [
        json.loads(row[0])
        for row in store._conn.execute("SELECT extra FROM edges WHERE kind = 'TESTED_BY'")
        if row[0]
    ]
    return any(e.get("laravel_kind") == "container_lookup" for e in tb_extras)


@pytest.mark.parametrize(("helper_source", "lookup"), [
    (
        "<?php\nfunction resolve(string $name) { return null; }\n",
        "resolve(A::class)",
    ),
    (
        "<?php\nfunction resolve(string $name) { return null; }\n",
        "\\resolve(A::class)",
    ),
    (
        "<?php\nfunction app(string $name) { return null; }\n",
        "app(A::class)",
    ),
    (
        "<?php\nfunction app(string $name) { return null; }\n",
        "\\app(A::class)",
    ),
    (
        "<?php\nfunction app() { return null; }\n",
        "app()->make(A::class)",
    ),
    (
        "<?php\nfunction app() { return null; }\n",
        "app()->makeWith(A::class, [])",
    ),
    (
        "<?php\nif (!function_exists('app')) {\n    function app() { return null; }\n}\n",
        "app(A::class)",
    ),
    (
        "<?php\nnamespace {\n    function resolve(string $name) { return null; }\n}\n",
        "resolve(A::class)",
    ),
])
@pytest.mark.parametrize("form", ["variable", "inline"])
def test_cross_file_global_function_shadows_container_lookup(
    tmp_path: Path, helper_source: str, lookup: str, form: str,
) -> None:
    body = (
        f"        $service = {lookup};\n        $service->execute(1);\n"
        if form == "variable"
        else f"        {lookup}->execute(1);\n"
    )
    store = _build_with_extra(tmp_path, body, {"app/helpers.php": helper_source})
    try:
        assert _container_edge_flags(store) == (False, False)
        assert not _has_lookup_tested_by(store)
    finally:
        store.close()

    assert _tests_for(tmp_path, _A, "A.execute") == {"test_it_runs": "ambiguous_call"}
    assert _tests_for(tmp_path, _B, "B.execute") == {"test_it_runs": "ambiguous_call"}


def test_cross_file_same_namespace_function_shadows_only_unqualified_calls(
    tmp_path: Path,
) -> None:
    helper = {
        "tests/Feature/helpers.php": (
            "<?php\nnamespace Tests\\Feature;\n"
            "function resolve(string $name) { return null; }\n"
        ),
    }

    # Unqualified call in the same namespace is shadowed.
    store = _build_with_extra(
        tmp_path / "unqualified",
        "        resolve(A::class)->execute(1);\n",
        helper,
    )
    try:
        assert _container_edge_flags(store) == (False, False)
        assert not _has_lookup_tested_by(store)
    finally:
        store.close()

    # Explicitly global call bypasses the namespace-local function.
    store = _build_with_extra(
        tmp_path / "global",
        "        \\resolve(A::class)->execute(1);\n",
        helper,
    )
    try:
        assert _container_edge_flags(store) == (True, True)
    finally:
        store.close()

    # Explicit global use function import bypasses the namespace-local function.
    store = _build_with_extra(
        tmp_path / "imported_global",
        "        resolve(A::class)->execute(1);\n",
        helper,
        facade_import="use function resolve;\n",
    )
    try:
        assert _container_edge_flags(store) == (True, True)
    finally:
        store.close()

    # Different namespace is unaffected.
    other_test = {
        "tests/Feature/OtherTest.php": (
            "<?php\nnamespace App\\Other;\n"
            "use App\\Actions\\A;\n"
            "class OtherTest {\n"
            "    public function test_other(): void { resolve(A::class)->execute(1); }\n"
            "}\n"
        ),
    }
    store = _build_with_extra(
        tmp_path / "other_ns",
        "        $x = 1;\n",
        {**helper, **other_test},
    )
    try:
        assert _container_edge_flags(store) == (True, True)
    finally:
        store.close()


def test_same_file_function_shadows_within_namespace_scope(tmp_path: Path) -> None:
    src = (
        "<?php\n"
        "namespace Demo {\n"
        "    function resolve(string $name) { return null; }\n"
        "    function first() { resolve(A::class)->execute(1); }\n"
        "    function second() { \\resolve(A::class)->execute(1); }\n"
        "}\n"
        "namespace Other {\n"
        "    function third() { resolve(A::class)->execute(1); }\n"
        "}\n"
    )
    _, edges = CodeParser().parse_bytes(tmp_path / "sample.php", src.encode())
    lookup_lines = [e.line for e in edges if e.extra.get("laravel_kind") == "container_lookup"]
    assert lookup_lines == [5, 8]


@pytest.mark.parametrize(("use_stmt", "call_expr", "pinned"), [
    ("use function App\\Support\\resolve;\n", "resolve(A::class)", False),
    ("use function App\\Support\\build as app;\n", "app(A::class)", False),
    ("use function App\\Support\\build as app;\n", "app()->make(A::class)", False),
    ("use function \\resolve as app;\n", "app()->make(A::class)", False),
    ("use function App\\Support\\a, App\\Support\\b as app;\n", "app(A::class)", False),
    ("use function App\\Support\\{app, resolve as make_it};\n", "app(A::class)", False),
    (
        "use App\\Support\\{function resolve, SomeClass, const FOO};\n",
        "resolve(A::class)",
        False,
    ),
    ("use function \\app;\n", "app(A::class)", True),
    ("use function resolve;\n", "resolve(A::class)", True),
])
def test_use_function_imports_control_container_lookup(
    tmp_path: Path, use_stmt: str, call_expr: str, pinned: bool,
) -> None:
    store = _build_with_extra(
        tmp_path,
        f"        $service = {call_expr};\n        $service->execute(1);\n",
        {},
        facade_import=use_stmt,
    )
    try:
        assert _container_edge_flags(store) == (pinned, pinned)
    finally:
        store.close()


def test_class_method_and_unrelated_namespace_do_not_shadow(tmp_path: Path) -> None:
    extra = {
        "app/Support/Factory.php": (
            "<?php\nnamespace App\\Support;\n"
            "class Factory {\n"
            "    public function resolve(string $name) { return null; }\n"
            "    public function app(string $name) { return null; }\n"
            "}\n"
        ),
        "app/Other/helpers.php": (
            "<?php\nnamespace App\\Other;\n"
            "function resolve(string $name) { return null; }\n"
            "function app(string $name) { return null; }\n"
        ),
    }
    store = _build_with_extra(
        tmp_path,
        "        $first = resolve(A::class);\n"
        "        $first->execute(1);\n"
        "        app(B::class)->execute(2);\n",
        extra,
    )
    try:
        assert _container_edge_flags(store) == (True, True)
    finally:
        store.close()
    assert _tests_for(tmp_path, _A, "A.execute") == {"test_it_runs": None}
    assert _tests_for(tmp_path, _B, "B.execute") == {"test_it_runs": None}


def test_incremental_update_adds_and_removes_shadowing_function(tmp_path: Path) -> None:
    store = _build(
        tmp_path,
        "        $service = resolve(A::class);\n"
        "        $service->execute(1);\n",
    )
    assert _container_edge_flags(store) == (True, True)
    assert _tests_for(tmp_path, _A, "A.execute") == {"test_it_runs": None}

    helper = tmp_path / "app/helpers.php"
    helper.write_text(
        "<?php\nfunction resolve(string $name) { return null; }\n",
        encoding="utf-8",
    )
    incremental_update(
        tmp_path, store, changed_files=["app/helpers.php"], reconcile_stale=False,
    )
    run_post_processing(store)
    assert _container_edge_flags(store) == (False, False)
    assert not _has_lookup_tested_by(store)
    assert _tests_for(tmp_path, _A, "A.execute") == {"test_it_runs": "ambiguous_call"}
    assert _tests_for(tmp_path, _B, "B.execute") == {"test_it_runs": "ambiguous_call"}

    helper.unlink()
    incremental_update(
        tmp_path, store, changed_files=["app/helpers.php"], reconcile_stale=False,
    )
    run_post_processing(store)
    assert _container_edge_flags(store) == (True, True)
    assert _has_lookup_tested_by(store)
    assert _tests_for(tmp_path, _A, "A.execute") == {"test_it_runs": None}
    assert _tests_for(tmp_path, _B, "B.execute") == {}
    store.close()


def test_non_container_calls_skip_function_scope_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []
    original = CodeParser._php_container_function_candidates

    def spy(function_node, **kwargs):
        seen.append(function_node.text.decode())
        return original(function_node, **kwargs)

    monkeypatch.setattr(
        CodeParser, "_php_container_function_candidates", staticmethod(spy),
    )
    source = (
        "<?php\nnamespace Demo;\n"
        "function run() { app('cache'); resolve('key'); mock(A::class); \\app(A::class); }\n"
    )
    _, edges = CodeParser().parse_bytes(tmp_path / "sample.php", source.encode())

    assert seen and set(seen) == {"\\app"}
    assert [e.line for e in edges if e.extra.get("laravel_kind") == "container_lookup"] == [3]
