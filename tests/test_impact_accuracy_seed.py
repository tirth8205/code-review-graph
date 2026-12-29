"""The co-change benchmark seeds its predictor with a file the graph holds.

``impact_accuracy`` grades the predictor in co-change mode by seeding it with
one changed file and checking which of the other changed files it finds. The
seed used to be the first changed file in sorted order. On 6 of the 11 graded
pinned commits in the 2026-08-02 capture that was a changelog, a docs page or
``requirements.txt``: a file with no nodes, so the predictor had nothing to
start from and the commit scored 0 for a reason that had nothing to do with
the graph.

The seed is now the first changed file that holds code, then the first that
holds any node. A commit where no changed file has a node is reported as
``status="no_seed"`` and counted, never scored.

Added in PR #1348.
"""

from __future__ import annotations

import csv
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from code_review_graph.eval.benchmarks import impact_accuracy

ROOT = Path(__file__).parents[1]

_MAIN = 'from helper import greet\n\n\ndef main():\n    greet("{word}")\n'
_HELPER = 'def greet(name):\n    print(f"{greeting} {{name}}")\n'


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(repo), capture_output=True, check=True)


def _repo(tmp_path: Path, second_commit: dict[str, str]) -> Path:
    """Two commits: a small Python project, then *second_commit*'s files."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    files = {
        "main.py": _MAIN.format(word="world"),
        "helper.py": _HELPER.format(greeting="Hello"),
        "CHANGES.rst": "Changes\n=======\n",
        "README.md": "# Demo\n",
        "notes.txt": "notes\n",
        "app.yml": "server:\n  port: 8000\n  host: localhost\n",
    }
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "initial")
    for name, text in second_commit.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "second")
    return repo


def _run(repo: Path) -> list[dict]:
    from code_review_graph.graph import GraphStore
    from code_review_graph.incremental import full_build, get_db_path

    store = GraphStore(get_db_path(repo))
    try:
        full_build(repo, store)
        config = {"name": "seed", "test_commits": [{"sha": "HEAD"}]}
        return impact_accuracy.run(repo, store, config)
    finally:
        store.close()


def test_old_seed_had_no_nodes_on_6_of_the_11_graded_commits():
    """The checked-in 2026-08-02 capture shows the fault this fixes.

    Its ``seed_file`` column holds the old pick, the first changed file by
    name. On 6 of its 11 graded co-change rows that file is a Markdown or RST
    doc, or one the parser has no language for, so the graph holds no code to
    seed from.
    """
    from code_review_graph.doc_links import DOC_LANGUAGES
    from code_review_graph.parser import CodeParser

    parser = CodeParser()
    graded: list[dict] = []
    for path in sorted((ROOT / "evaluate" / "results").glob("*_impact_accuracy_2026-08-02.csv")):
        with open(path, encoding="utf-8", newline="") as f:
            graded += [
                row for row in csv.DictReader(f)
                if row["ground_truth_mode"] == impact_accuracy.MODE_CO_CHANGE
                and row["status"] == "ok"
            ]
    no_node = sorted(
        row["seed_file"] for row in graded
        if parser.detect_language(Path(row["seed_file"])) in (None, *DOC_LANGUAGES)
    )
    assert len(graded) == 11
    assert no_node == [
        "CHANGELOG.md",
        "CHANGES.rst",
        "docs/en/docs/advanced/stream-data.md",
        "docs/en/docs/advanced/stream-data.md",
        "docs/patterns/streaming.rst",
        "requirements.txt",
    ]


def _co_change_row(results: list[dict]) -> dict:
    rows = [r for r in results if r["ground_truth_mode"] == impact_accuracy.MODE_CO_CHANGE]
    assert len(rows) == 1, rows
    return rows[0]


def test_seed_skips_a_changed_file_with_no_nodes(tmp_path):
    """``CHANGES.rst`` sorts first but has no nodes, so it is not the seed."""
    repo = _repo(tmp_path, {
        "CHANGES.rst": "Changes\n=======\n\n- Friendlier greeting.\n",
        "helper.py": _HELPER.format(greeting="Hi"),
        "main.py": _MAIN.format(word="there"),
    })

    row = _co_change_row(_run(repo))

    assert row["status"] == "ok", row
    assert row["seed_file"] == "helper.py"
    # The other two files are still the ground truth: the changelog stays in
    # it, so a graph that cannot predict it is still charged for the miss.
    assert row["actual_files"] == 2
    # main.py imports and calls helper.py, so a real seed finds it.
    assert row["predicted_files"] > 0
    assert row["true_positives"] >= 1
    assert row["recall"] > 0


def test_seed_prefers_code_over_a_file_that_only_has_yaml_keys(tmp_path):
    """``app.yml`` has nodes (its keys) and sorts first, but code wins."""
    repo = _repo(tmp_path, {
        "app.yml": "server:\n  port: 9000\n  host: localhost\n",
        "helper.py": _HELPER.format(greeting="Hi"),
        "main.py": _MAIN.format(word="there"),
    })

    row = _co_change_row(_run(repo))

    assert row["status"] == "ok", row
    assert row["seed_file"] == "helper.py"


def test_commit_with_no_node_in_any_changed_file_is_no_seed(tmp_path):
    """Nothing to seed from: the row is kept, marked and counted, never scored."""
    repo = _repo(tmp_path, {
        "README.md": "# Demo\n\nMore words.\n",
        "notes.txt": "more notes\n",
    })

    results = _run(repo)
    row = _co_change_row(results)

    assert row["status"] == impact_accuracy.STATUS_NO_SEED
    assert row["seed_file"] == ""
    assert "seed" in row["error"]
    assert row["precision"] == row["recall"] == row["f1"] == ""

    agg = impact_accuracy.aggregate(results)
    assert agg["no_seed_rows"] == 1
    assert agg["co_change"]["ok_rows"] == 0
    assert agg["co_change"]["mean_recall"] is None


def test_single_file_commit_is_still_reported_as_single_file(tmp_path):
    """A one-file commit is skipped for that reason, even when it has no node."""
    repo = _repo(tmp_path, {"README.md": "# Demo\n\nChanged.\n"})

    results = _run(repo)
    row = _co_change_row(results)

    assert row["status"] == "skipped"
    assert "single-file" in row["error"]
    assert row["seed_file"] == "README.md"
    agg = impact_accuracy.aggregate(results)
    assert agg["skipped_rows"] == 1
    assert agg["no_seed_rows"] == 0


@dataclass
class _Node:
    kind: str
    language: str = "python"


class _Store:
    def __init__(
        self,
        kinds_by_file: dict[str, list[str]],
        language_by_file: dict[str, str] | None = None,
    ):
        self._kinds = kinds_by_file
        self._languages = language_by_file or {}

    def get_nodes_by_file(self, path: str) -> list[_Node]:
        language = self._languages.get(path, "python")
        return [_Node(kind, language) for kind in self._kinds.get(path, [])]


@pytest.mark.parametrize(
    ("kinds_by_file", "expected"),
    [
        # Code beats an earlier file with only data-key or File nodes.
        ({"/r/a.yml": ["File", "YamlPath"], "/r/b.json": ["File"], "/r/c.py": ["File", "Function"]},
         "/r/c.py"),
        # Among code files, sorted order decides.
        ({"/r/z.py": ["Class"], "/r/m.go": ["Function"]}, "/r/m.go"),
        # No code anywhere: the first file with any node.
        ({"/r/a.md": [], "/r/b.yml": ["YamlPath"], "/r/c.json": ["JsonPath"]}, "/r/b.yml"),
        # No node anywhere: nothing to seed from.
        ({"/r/a.md": [], "/r/b.txt": []}, None),
    ],
)
def test_pick_seed_order(kinds_by_file, expected):
    store = _Store(kinds_by_file)
    assert impact_accuracy._pick_seed(store, set(kinds_by_file)) == expected


def test_pick_seed_passes_over_markdown_and_rst_docs():
    """Doc files hold sections, not code, so they count as holding no node."""
    kinds = {
        "/r/CHANGES.rst": ["File", "DocSection"],
        "/r/README.md": ["File", "DocSection"],
        "/r/b.yml": ["YamlPath"],
    }
    languages = {"/r/CHANGES.rst": "rst", "/r/README.md": "markdown", "/r/b.yml": "yaml"}
    store = _Store(kinds, languages)

    assert impact_accuracy._pick_seed(store, set(kinds)) == "/r/b.yml"
    assert impact_accuracy._pick_seed(store, set(kinds) - {"/r/b.yml"}) is None
