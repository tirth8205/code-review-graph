"""A PHP call on ``new A()`` or ``app(A::class)`` can only reach a method of ``A``.

That is ``A``'s own method, or the one ``A`` inherits. A same-named method of
another class that the file imports is no answer (#1290). When no class ``A``
in the graph can be meant, the call is recorded as unresolved, so
``callers_of`` does not list it under every method of that name. When ``A`` is
in the graph but neither has nor inherits the method, a trait ``A`` uses may
hold it, so the call is not marked and ``callers_of`` still lists it. Files
with no namespace share the global one, and PHP class names ignore case.
``new self()``, ``new static()`` and ``new parent()`` name the caller's own
class or its parent. From PR #1315.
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


def _build(tmp_path: Path, files: dict[str, str], *, composer: bool = True) -> None:
    if composer:
        files = {"composer.json": _COMPOSER, **files}
    for rel, source in files.items():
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


@pytest.mark.parametrize("composer", [True, False], ids=["composer", "no-composer"])
@pytest.mark.parametrize("call", [r"(new M\Post())->save()", r"app(M\Post::class)->save()"])
def test_namespace_alias_keeps_the_real_caller(tmp_path: Path, composer: bool, call: str):
    _build(tmp_path, {
        "app/Models/Post.php": (
            "<?php\nnamespace App\\Models;\nclass Post { public function save() {} }\n"
        ),
        "app/Support/Other.php": _OTHER.replace("helper", "save"),
        "app/Http/Caller.php": (
            "<?php\nnamespace App\\Http;\nuse App\\Models as M;\n"
            f"class Caller {{ public function run() {{ {call}; }} }}\n"
        ),
    }, composer=composer)
    post = "app/Models/Post.php::Post.save"
    assert _callers(tmp_path, post) == {"run"}
    assert _callers(tmp_path, "app/Support/Other.php::Other.save") == set()
    target, extra = _call_extra(tmp_path, "app/Http/Caller.php::Caller.run")
    assert target == f"{tmp_path.as_posix()}/{post}"
    assert "unresolved_targets" not in extra


@pytest.mark.parametrize("call", [
    r"$post = new \M\Post(); $post->save()",
    r"app(\M\Post::class)->save()",
])
def test_absolute_receiver_bypasses_namespace_alias(tmp_path: Path, call: str):
    _build(tmp_path, {
        "lib/Post.php": "<?php\nnamespace M;\nclass Post { public function save() {} }\n",
        "app/Models/Post.php": (
            "<?php\nnamespace App\\Models;\nclass Post { public function save() {} }\n"
        ),
        "app/Caller.php": (
            "<?php\nnamespace App;\nuse App\\Models as M;\n"
            f"class Caller {{ public function run() {{ {call}; }} }}\n"
        ),
    })
    assert _callers(tmp_path, "lib/Post.php::Post.save") == {"run"}
    assert _callers(tmp_path, "app/Models/Post.php::Post.save") == set()


def test_namespace_alias_is_local_to_each_block(tmp_path: Path):
    _build(tmp_path, {
        "app/Models/Post.php": (
            "<?php\nnamespace App\\Models;\nclass Post { public function save() {} }\n"
        ),
        "app/Other/Post.php": (
            "<?php\nnamespace App\\Other;\nclass Post { public function save() {} }\n"
        ),
        "app/Caller.php": r"""<?php
namespace App\Http {
    use App\Models as M;
    use App\Other\Post;
    class Caller { public function run() { (new m\Post())->save(); } }
}
namespace App\Jobs {
    use App\Other as M;
    class Job { public function handle() { app(M\Post::class)->save(); } }
}
""",
    })
    assert _callers(tmp_path, "app/Models/Post.php::Post.save") == {"run"}
    assert _callers(tmp_path, "app/Other/Post.php::Post.save") == {"handle"}


@pytest.mark.parametrize("body", [
    "return (new Child())->helper();",
    "$c = new Child(); return $c->helper();",
    "return app(Child::class)->helper();",
    "return (new static())->helper();",
    "return (new self)->helper();",
    "return (new parent())->helper();",
    # PHP class names ignore case.
    "return (new child())->helper();",
    "return app(CHILD::class)->helper();",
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


def test_a_class_without_the_method_takes_no_other_class_method(tmp_path: Path) -> None:
    # ``Plain`` is in the graph with no ``helper``. ``Base`` and ``Other`` are
    # imported and have one, but neither is ``Plain``'s.
    _build(tmp_path, {
        "app/Support/Base.php": _BASE,
        "app/Support/Other.php": _OTHER,
        "app/Models/Plain.php": "<?php\nnamespace App\\Models;\n\nclass Plain\n{\n}\n",
        "app/Models/Child.php": _child("return (new Plain())->helper();"),
    })

    target, extra = _call_extra(tmp_path, "app/Models/Child.php::Child.run")
    assert target == "helper"
    assert "unresolved_targets" not in extra


_SLUGGABLE = (
    "<?php\n"
    "namespace App\\Traits;\n"
    "\n"
    "trait Sluggable\n"
    "{\n"
    "    public function slugify(): string\n"
    "    {\n"
    "        return 's';\n"
    "    }\n"
    "}\n"
)

_POST = (
    "<?php\n"
    "namespace App\\Models;\n"
    "\n"
    "use App\\Traits\\Sluggable;\n"
    "\n"
    "class Post\n"
    "{\n"
    "    use Sluggable;\n"
    "}\n"
)

_TRAIT_CALLS = [
    "return (new Post())->slugify();",
    "return app(Post::class)->slugify();",
    "$p = new Post(); return $p->slugify();",
]


def _post_caller(body: str, *, import_trait: bool) -> str:
    return (
        "<?php\n"
        "namespace App\\Http;\n"
        "\n"
        "use App\\Models\\Post;\n"
        + ("use App\\Traits\\Sluggable;\n" if import_trait else "")
        + "\n"
        "class Caller\n"
        "{\n"
        "    public function run(): string\n"
        "    {\n"
        f"        {body}\n"
        "    }\n"
        "}\n"
    )


@pytest.mark.parametrize("body", _TRAIT_CALLS)
def test_a_method_from_a_trait_is_not_marked_unresolved(tmp_path: Path, body: str) -> None:
    # The graph keeps no record of ``use Sluggable;``, so ``Post`` seems to
    # have no ``slugify``. The trait may hold it, so the call keeps no mark
    # and ``callers_of`` still lists it.
    _build(tmp_path, {
        "app/Traits/Sluggable.php": _SLUGGABLE,
        "app/Models/Post.php": _POST,
        "app/Http/Caller.php": _post_caller(body, import_trait=False),
    })

    target, extra = _call_extra(tmp_path, "app/Http/Caller.php::Caller.run")
    assert target == "slugify"
    assert "unresolved_targets" not in extra
    assert _callers(tmp_path, "app/Traits/Sluggable.php::Sluggable.slugify") == {"run"}


@pytest.mark.parametrize("body", _TRAIT_CALLS)
def test_a_trait_the_file_imports_answers_the_call(tmp_path: Path, body: str) -> None:
    _build(tmp_path, {
        "app/Traits/Sluggable.php": _SLUGGABLE,
        "app/Models/Post.php": _POST,
        "app/Http/Caller.php": _post_caller(body, import_trait=True),
    })

    target, extra = _call_extra(tmp_path, "app/Http/Caller.php::Caller.run")
    assert target == f"{tmp_path.as_posix()}/app/Traits/Sluggable.php::Sluggable.slugify"
    assert "unresolved_targets" not in extra
    assert _callers(tmp_path, "app/Traits/Sluggable.php::Sluggable.slugify") == {"run"}


def _global_caller(body: str, head: str = "") -> str:
    return (
        "<?php\n"
        f"{head}"
        "class Caller\n"
        "{\n"
        "    public function run(): int\n"
        "    {\n"
        f"        {body}\n"
        "    }\n"
        "}\n"
    )


def _global_class(name: str, *, extends: str = "", returns: int = 0) -> str:
    method = (
        "    public function helper(): int\n"
        "    {\n"
        f"        return {returns};\n"
        "    }\n"
        if returns else ""
    )
    parent = f" extends {extends}" if extends else ""
    return f"<?php\nclass {name}{parent}\n{{\n{method}}}\n"


@pytest.mark.parametrize("head", ["", "require_once __DIR__ . '/Child.php';\n"])
@pytest.mark.parametrize("body", [
    "return (new Child())->helper();",
    "$c = new Child(); return $c->helper();",
])
def test_files_with_no_namespace_share_the_global_one(
    tmp_path: Path, head: str, body: str,
) -> None:
    _build(tmp_path, {
        "lib/Base.php": _global_class("Base", returns=1),
        "lib/Child.php": _global_class("Child", extends="Base"),
        "lib/Caller.php": _global_caller(body, head),
    })

    target, extra = _call_extra(tmp_path, "lib/Caller.php::Caller.run")
    assert target == f"{tmp_path.as_posix()}/lib/Base.php::Base.helper"
    assert "unresolved_targets" not in extra
    assert _callers(tmp_path, "lib/Base.php::Base.helper") == {"run"}


def test_two_classes_of_that_name_leave_the_call_unmarked(tmp_path: Path) -> None:
    # Two global ``Child`` classes: the file does not say which, so the call
    # is neither bound nor marked, and ``callers_of`` lists it under each.
    _build(tmp_path, {
        "lib/Child.php": _global_class("Child", returns=2),
        "legacy/Child.php": _global_class("Child", returns=3),
        "lib/Caller.php": _global_caller("return (new Child())->helper();"),
    })

    target, extra = _call_extra(tmp_path, "lib/Caller.php::Caller.run")
    assert target == "helper"
    assert "unresolved_targets" not in extra
    assert _callers(tmp_path, "lib/Child.php::Child.helper") == {"run"}
    assert _callers(tmp_path, "legacy/Child.php::Child.helper") == {"run"}
