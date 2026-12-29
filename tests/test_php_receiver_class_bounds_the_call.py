"""A PHP call on ``new A()`` or ``app(A::class)`` can only reach a method of ``A``.

That is ``A``'s own method, or the one ``A`` inherits. A same-named method of
another class that the file imports is no answer (#1290). When no method of
``A`` fits, the call is recorded as unresolved, so ``callers_of`` does not
list it under every method of that name. ``new self()``, ``new static()`` and
``new parent()`` name the caller's own class or its parent. From PR #1315.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph

_COMPOSER = '{"autoload": {"psr-4": {"App\\\\": "app/"}}}\n'

_BASE = (
    "<?php\n"
    "namespace App\\Support;\n"
    "\n"
    "class Base\n"
    "{\n"
    "    public function helper(): int\n"
    "    {\n"
    "        return 1;\n"
    "    }\n"
    "}\n"
)

_OTHER = (
    "<?php\n"
    "namespace App\\Support;\n"
    "\n"
    "class Other\n"
    "{\n"
    "    public function helper(): int\n"
    "    {\n"
    "        return 2;\n"
    "    }\n"
    "}\n"
)


def _child(body: str) -> str:
    return (
        "<?php\n"
        "namespace App\\Models;\n"
        "\n"
        "use App\\Support\\Base;\n"
        "use App\\Support\\Other;\n"
        "\n"
        "class Child extends Base\n"
        "{\n"
        "    public function run(): int\n"
        "    {\n"
        f"        {body}\n"
        "    }\n"
        "}\n"
    )


def _build(tmp_path: Path, files: dict[str, str]) -> None:
    for rel, source in {"composer.json": _COMPOSER, **files}.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir(exist_ok=True)
    store = GraphStore(graph_dir / "graph.db")
    try:
        full_build(tmp_path, store)
        run_post_processing(store)
    finally:
        store.close()


def _callers(tmp_path: Path, target: str) -> set[str]:
    result = query_graph(
        "callers_of", f"{tmp_path}/{target}", repo_root=str(tmp_path),
    )
    assert result["status"] == "ok"
    return {row["name"] for row in result["results"]}


def _call_extra(tmp_path: Path, source: str) -> tuple[str, dict]:
    store = GraphStore(tmp_path / ".code-review-graph" / "graph.db")
    try:
        row = store._conn.execute(
            "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' "
            "AND source_qualified = ? AND extra LIKE '%receiver_scope%'",
            (f"{tmp_path.as_posix()}/{source}",),
        ).fetchone()
    finally:
        store.close()
    assert row is not None
    return row["target_qualified"], json.loads(row["extra"])


@pytest.mark.parametrize("body", [
    "return (new Child())->helper();",
    "$c = new Child(); return $c->helper();",
    "return app(Child::class)->helper();",
    "return (new static())->helper();",
    "return (new self)->helper();",
    "return (new parent())->helper();",
])
def test_a_named_class_reaches_the_method_it_inherits(tmp_path: Path, body: str) -> None:
    _build(tmp_path, {
        "app/Support/Base.php": _BASE,
        "app/Support/Other.php": _OTHER,
        "app/Models/Child.php": _child(body),
    })

    assert _callers(tmp_path, "app/Support/Base.php::Base.helper") == {"run"}
    assert _callers(tmp_path, "app/Support/Other.php::Other.helper") == set()


def test_no_method_of_the_named_class_is_recorded_as_unresolved(tmp_path: Path) -> None:
    # ``Missing`` is in no file, and ``Other`` is imported with a ``helper``.
    _build(tmp_path, {
        "app/Support/Base.php": _BASE,
        "app/Support/Other.php": _OTHER,
        "app/Models/Child.php": _child("return app(Missing::class)->helper();"),
    })

    target, extra = _call_extra(tmp_path, "app/Models/Child.php::Child.run")
    assert target == "helper"
    assert extra["unresolved_targets"] == []
    assert _callers(tmp_path, "app/Support/Other.php::Other.helper") == set()
    assert _callers(tmp_path, "app/Support/Base.php::Base.helper") == set()


@pytest.mark.parametrize("namespace", ["namespace App\\Models;\n\n", ""])
def test_adding_the_named_class_later_binds_the_call(tmp_path: Path, namespace: str) -> None:
    # Only the new file is parsed again, not the call site. The update must
    # end where a fresh build does, with and without a namespace.
    child = _child("return app(Missing::class)->helper();").replace(
        "class Child extends Base", "class Child",
    )
    _build(tmp_path, {
        "app/Support/Other.php": _OTHER,
        "app/Models/Child.php": child.replace("namespace App\\Models;\n\n", namespace),
    })
    (tmp_path / "app/Models/Missing.php").write_text(
        "<?php\n"
        f"{namespace}"
        "class Missing\n"
        "{\n"
        "    public function helper(): int\n"
        "    {\n"
        "        return 3;\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )
    store = GraphStore(tmp_path / ".code-review-graph" / "graph.db")
    try:
        incremental_update(tmp_path, store, changed_files=["app/Models/Missing.php"])
        bound = store._conn.execute(
            "SELECT COUNT(*) FROM edges WHERE kind = 'CALLS' AND target_qualified = ?",
            (f"{tmp_path.as_posix()}/app/Models/Missing.php::Missing.helper",),
        ).fetchone()[0]
        assert bound == 1
        run_post_processing(store)
    finally:
        store.close()

    target, extra = _call_extra(tmp_path, "app/Models/Child.php::Child.run")
    assert target == f"{tmp_path.as_posix()}/app/Models/Missing.php::Missing.helper"
    assert "unresolved_targets" not in extra
    assert _callers(tmp_path, "app/Support/Other.php::Other.helper") == set()
