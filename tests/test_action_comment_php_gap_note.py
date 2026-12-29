"""The Action comment says PHP test gaps are estimates, from a real analysis (#1243).

A Laravel test reaches code through the service container or an HTTP route,
and the graph traces neither, so ``analyze_changes`` already said in its
summary that a PHP gap is a guess. The Action comment is rendered from the
report's fields, not its summary, so the warning was lost on the way. The
report now carries ``test_gaps_php_uncertain`` and the renderer prints the
note from it.

These tests run the whole path the Action runs: build a graph, analyse a
change, write the report as JSON the way ``detect-changes`` prints it, and
render the comment. The flag has to be true only when a gap is in PHP: a
PHP change that has its own test, next to a gap in another language, must
not get the note.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from code_review_graph.changes import analyze_changes
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.postprocessing import run_post_processing

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "render_pr_comment.py"
_spec = importlib.util.spec_from_file_location("render_pr_comment_php_note", _SCRIPT)
assert _spec is not None and _spec.loader is not None
render = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render)

_NOTE = "PHP test gaps are estimates"

_COMPOSER = '{"autoload": {"psr-4": {"App\\\\": "app/"}}}\n'

_SERVICE = (
    "<?php\n"
    "namespace App\\Services;\n"
    "\n"
    "class InvoiceService\n"
    "{\n"
    "    public function total(array $lines): int\n"
    "    {\n"
    "        return array_sum($lines);\n"
    "    }\n"
    "}\n"
)

# Reaches the service only through an HTTP route, which the graph cannot follow.
_HTTP_TEST = (
    "<?php\n"
    "namespace Tests\\Feature;\n"
    "\n"
    "use Tests\\TestCase;\n"
    "\n"
    "class InvoiceTest extends TestCase\n"
    "{\n"
    "    public function test_invoice_page(): void\n"
    "    {\n"
    "        $this->get('/invoice')->assertOk();\n"
    "    }\n"
    "}\n"
)

# Calls the service directly, so the graph records it as its test.
_DIRECT_TEST = (
    "<?php\n"
    "namespace Tests\\Unit;\n"
    "\n"
    "use App\\Services\\InvoiceService;\n"
    "use PHPUnit\\Framework\\TestCase;\n"
    "\n"
    "class InvoiceServiceTest extends TestCase\n"
    "{\n"
    "    public function test_total(): void\n"
    "    {\n"
    "        $service = new InvoiceService();\n"
    "        $this->assertSame(6, $service->total([1, 2, 3]));\n"
    "    }\n"
    "}\n"
)

_PYTHON = "def summarise(values):\n    return sum(values)\n"


def _comment(tmp_path: Path, files: dict[str, str], changed: list[str]) -> tuple[dict, str]:
    """Build a graph, analyse *changed*, and render the Action comment."""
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
        paths = [str(tmp_path / rel) for rel in changed]
        result = analyze_changes(store, paths, {p: [(1, 20)] for p in paths})
    finally:
        store.close()
    # Through JSON, as ``detect-changes`` prints it and the Action reads it.
    report = json.loads(json.dumps(result, default=str))
    return report, render.render_markdown(report)


def test_a_php_gap_puts_the_note_in_the_comment(tmp_path: Path) -> None:
    report, comment = _comment(tmp_path, {
        "composer.json": _COMPOSER,
        "app/Services/InvoiceService.php": _SERVICE,
        "tests/Feature/InvoiceTest.php": _HTTP_TEST,
    }, ["app/Services/InvoiceService.php"])

    assert "total" in {gap["name"] for gap in report["test_gaps"]}
    assert report["test_gaps_php_uncertain"] is True
    assert _NOTE in comment


def test_the_note_stays_when_the_gap_rows_are_cut(tmp_path: Path) -> None:
    report, _ = _comment(tmp_path, {
        "composer.json": _COMPOSER,
        "app/Services/InvoiceService.php": _SERVICE,
        "tests/Feature/InvoiceTest.php": _HTTP_TEST,
    }, ["app/Services/InvoiceService.php"])
    report["test_gaps"] = []

    assert _NOTE in render.render_markdown(report)


def test_a_gap_in_another_language_gets_no_note(tmp_path: Path) -> None:
    report, comment = _comment(
        tmp_path, {"tools/report.py": _PYTHON}, ["tools/report.py"],
    )

    assert "summarise" in {gap["name"] for gap in report["test_gaps"]}
    assert report["test_gaps_php_uncertain"] is False
    assert _NOTE not in comment


def test_a_tested_php_change_beside_a_python_gap_gets_no_note(tmp_path: Path) -> None:
    report, comment = _comment(tmp_path, {
        "composer.json": _COMPOSER,
        "app/Services/InvoiceService.php": _SERVICE,
        "tests/Unit/InvoiceServiceTest.php": _DIRECT_TEST,
        "tools/report.py": _PYTHON,
    }, ["app/Services/InvoiceService.php", "tools/report.py"])

    gap_names = {gap["name"] for gap in report["test_gaps"]}
    assert "summarise" in gap_names
    assert "total" not in gap_names
    assert report["test_gaps_php_uncertain"] is False
    assert _NOTE not in comment
