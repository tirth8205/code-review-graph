"""``diff.indentHeuristic=false`` in the git config does not change what a diff marks.

Follow-up to merge batch #1401, source PR #1339. ``_PLAIN_DIFF_OPTIONS`` passes
``--indent-heuristic`` so the user's config cannot turn it off. Without it,
git slides the hunk for a new function in spaced code down onto the next one,
and the untouched function ``c`` is marked as changed too.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from code_review_graph.changes import analyze_changes, parse_git_diff_ranges
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build

OLD = """\
@cached
def a():
    pass


@cached
def c():
    pass
"""
NEW = OLD.replace("@cached\ndef c", "@cached\ndef b():\n    pass\n\n\n@cached\ndef c")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_new_function_in_spaced_code_marks_only_itself(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "diff.indentHeuristic", "false")
    path = tmp_path / "m.py"
    path.write_text(OLD, encoding="utf-8")
    _git(tmp_path, "add", "m.py")
    _git(tmp_path, "commit", "-q", "-m", "base")
    path.write_text(NEW, encoding="utf-8")

    # The added lines are b and the blank lines after it, not c's decorator.
    assert parse_git_diff_ranges(str(tmp_path), "HEAD") == {"m.py": [(6, 10)]}
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        result = analyze_changes(store, ["m.py"], repo_root=str(tmp_path), base="HEAD")
    assert {f["name"] for f in result["changed_functions"]} == {"b"}
