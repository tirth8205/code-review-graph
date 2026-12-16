"""A PHP receiver's class binds only to a class in the namespace it names (#850).

``use Illuminate\\Contracts\\Config\\Repository;`` then
``app(Repository::class)->get()`` types the receiver as the framework's
``Illuminate\\Contracts\\Config\\Repository``. The repository's own
``App\\Repositories\\Repository::get`` shares only the short name, yet the
graph bound the call to it, because an import whose last part matched the short
name was taken as proof. The test was then counted as coverage for a method it
never runs. ``new Repository()`` did the same before #850; container lookups
just made it far more common, since they are how Laravel code reaches framework
contracts. A receiver class that names its namespace now binds only to a class
declared in that namespace.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.changes import analyze_changes
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph

_COMPOSER = '{"autoload": {"psr-4": {"App\\\\": "app/"}}}\n'

_REPOSITORY = "app/Repositories/Repository.php"
_KERNEL = "app/Console/Kernel.php"
_TEST = "tests/Feature/FrameworkTest.php"

_REPO_FILES = {
    _REPOSITORY: (
        "<?php\n"
        "namespace App\\Repositories;\n"
        "\n"
        "class Repository\n"
        "{\n"
        "    public function get(string $key): string\n"
        "    {\n"
        "        return $key;\n"
        "    }\n"
        "}\n"
    ),
    _KERNEL: (
        "<?php\n"
        "namespace App\\Console;\n"
        "\n"
        "class Kernel\n"
        "{\n"
        "    public function call(string $command): int\n"
        "    {\n"
        "        return 0;\n"
        "    }\n"
        "}\n"
    ),
}


def _test_file(uses: str, body: str) -> str:
    return (
        "<?php\n"
        "namespace Tests\\Feature;\n"
        "\n"
        f"{uses}"
        "use Tests\\TestCase;\n"
        "\n"
        "class FrameworkTest extends TestCase\n"
        "{\n"
        "    public function test_it_reads_config(): void\n"
        "    {\n"
        f"{body}"
        "    }\n"
        "}\n"
    )


def _build(tmp_path: Path, uses: str, body: str, *, composer: bool = True) -> GraphStore:
    files = dict(_REPO_FILES)
    files[_TEST] = _test_file(uses, body)
    if composer:
        files["composer.json"] = _COMPOSER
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


def _call_targets(store: GraphStore, method: str) -> list[str]:
    return [
        row["target_qualified"]
        for row in store._conn.execute(
            "SELECT target_qualified FROM edges WHERE kind = 'CALLS' "
            "AND file_path LIKE ? AND (target_qualified = ? "
            "OR target_qualified LIKE ?)",
            (f"%{_TEST}", method, f"%{method}"),
        ).fetchall()
    ]


def _direct_tests(tmp_path: Path, rel: str, name: str) -> set[str]:
    result = query_graph(
        "tests_for", f"{tmp_path}/{rel}::{name}", repo_root=str(tmp_path),
    )
    assert result["status"] == "ok"
    return {
        row["name"] for row in result["results"] if not row.get("inferred_by")
    }


_FRAMEWORK_CALLS = [
    pytest.param(
        "use Illuminate\\Contracts\\Config\\Repository;\n",
        "        $config = app(Repository::class);\n"
        "        $config->get('app.name');\n",
        _REPOSITORY, "Repository.get",
        id="config-repository-in-a-variable",
    ),
    pytest.param(
        "use Illuminate\\Contracts\\Config\\Repository;\n",
        "        app(Repository::class)->get('app.name');\n",
        _REPOSITORY, "Repository.get",
        id="config-repository-inline",
    ),
    pytest.param(
        "use Illuminate\\Contracts\\Config\\Repository;\n",
        "        $config = new Repository();\n"
        "        $config->get('app.name');\n",
        _REPOSITORY, "Repository.get",
        id="config-repository-built-with-new",
    ),
    pytest.param(
        "use Illuminate\\Contracts\\Console\\Kernel;\n",
        "        app(Kernel::class)->call('migrate');\n",
        _KERNEL, "Kernel.call",
        id="console-kernel-inline",
    ),
]


@pytest.mark.parametrize("uses, body, rel, name", _FRAMEWORK_CALLS)
@pytest.mark.parametrize("composer", [True, False], ids=["composer", "no-composer"])
def test_a_framework_class_is_not_taken_for_a_repo_class_of_the_same_name(
    tmp_path: Path, uses: str, body: str, rel: str, name: str, composer: bool,
) -> None:
    store = _build(tmp_path, uses, body, composer=composer)
    method = name.rpartition(".")[2]
    targets = _call_targets(store, method)
    store.close()

    assert targets, "the call should still be in the graph"
    assert not any(target.endswith(f"{rel}::{name}") for target in targets)
    assert _direct_tests(tmp_path, rel, name) == set()


def test_the_framework_call_leaves_the_repo_method_a_test_gap(tmp_path: Path) -> None:
    store = _build(
        tmp_path,
        "use Illuminate\\Contracts\\Config\\Repository;\n",
        "        app(Repository::class)->get('app.name');\n",
    )
    path = str(tmp_path / _REPOSITORY)

    result = analyze_changes(store, [path], {path: [(1, 10)]})
    store.close()

    assert "get" in {gap["name"] for gap in result["test_gaps"]}


@pytest.mark.parametrize("composer", [True, False], ids=["composer", "no-composer"])
@pytest.mark.parametrize("body", [
    "        app(Repository::class)->get('app.name');\n",
    "        $config = new Repository();\n        $config->get('app.name');\n",
], ids=["container", "new"])
def test_the_repo_class_itself_still_binds(
    tmp_path: Path, body: str, composer: bool,
) -> None:
    store = _build(
        tmp_path, "use App\\Repositories\\Repository;\n", body, composer=composer,
    )
    rows = store._conn.execute(
        "SELECT target_qualified, extra FROM edges WHERE kind = 'CALLS' "
        "AND target_qualified LIKE ?",
        (f"%{_REPOSITORY}::Repository.get",),
    ).fetchall()
    store.close()

    assert len(rows) == 1
    assert json.loads(rows[0]["extra"])["receiver_scope"] == "App\\Repositories\\Repository"
    assert _direct_tests(tmp_path, _REPOSITORY, "Repository.get") == {
        "test_it_reads_config",
    }
