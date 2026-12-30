"""The ``changed-lines`` check fails only a change the tests really miss.

``scripts/changed_lines.py`` compares a pull request's changed package lines
with the coverage report. It must fail when most of a large change is not run,
stay quiet for a small one, and say so when it could not check at all.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "changed_lines.py"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _source(names: list[str]) -> str:
    return "".join(f"{name} = 1\n" for name in names)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A repository whose package has one file of 20 lines, committed."""
    root = tmp_path / "repo"
    (root / "code_review_graph" / "tools").mkdir(parents=True)
    (root / "code_review_graph" / "mod.py").write_text(
        _source([f"old{n}" for n in range(1, 21)]), encoding="utf-8"
    )
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    return root


def _commit(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")


def _report(repo: Path, files: dict[str, dict[int, int]]) -> None:
    """Write a coverage report; names are relative to the package, as real ones are."""
    classes = "".join(
        f'<class name="x" filename="{name}"><lines>'
        + "".join(f'<line number="{n}" hits="{hits}"/>' for n, hits in lines.items())
        + "</lines></class>"
        for name, lines in files.items()
    )
    (repo / "coverage.xml").write_text(
        f'<?xml version="1.0" ?>\n<coverage><packages><package name="."><classes>{classes}'
        "</classes></package></packages></coverage>\n",
        encoding="utf-8",
    )


def _check(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], cwd=repo, capture_output=True, text=True,
        encoding="utf-8", check=False,
    )


def test_a_large_change_that_no_test_runs_fails_and_names_the_lines(repo: Path) -> None:
    _commit(repo, "code_review_graph/tools/new.py", _source([f"n{n}" for n in range(1, 31)]))
    # Lines 1 to 19 ran; 20 to 30, eleven lines, did not.
    _report(repo, {"tools/new.py": {n: int(n < 20) for n in range(1, 31)}})
    result = _check(repo, "--summary", "summary.md")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "| `code_review_graph/tools/new.py` | 20-30 |" in result.stdout
    assert "19 of the 30 changed lines (63.3%) and miss 11" in result.stdout
    assert (repo / "summary.md").read_text(encoding="utf-8").strip() == result.stdout.strip()


def test_ten_missed_lines_never_fail_a_change(repo: Path) -> None:
    _commit(repo, "code_review_graph/new.py", _source([f"n{n}" for n in range(1, 11)]))
    _report(repo, {"new.py": dict.fromkeys(range(1, 11), 0)})
    result = _check(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 of the 10 changed lines (0.0%) and miss 10" in result.stdout
    assert "| `code_review_graph/new.py` | 1-10 |" in result.stdout


@pytest.mark.parametrize(("ran", "code"), [(85, 0), (84, 1)])
def test_the_limit_is_85_percent(repo: Path, ran: int, code: int) -> None:
    _commit(repo, "code_review_graph/new.py", _source([f"n{n}" for n in range(1, 101)]))
    _report(repo, {"new.py": {n: int(n <= ran) for n in range(1, 101)}})
    result = _check(repo)
    assert result.returncode == code, result.stdout + result.stderr


def test_only_the_changed_lines_count(repo: Path) -> None:
    """Old lines no test runs are not this change's fault."""
    names = [f"old{n}" for n in range(1, 21)]
    names[4] = "changed"
    names.insert(10, "added")
    _commit(repo, "code_review_graph/mod.py", _source(names))
    _report(repo, {"mod.py": {n: int(n == 5) for n in range(1, 22)}})
    result = _check(repo)
    assert "1 of the 2 changed lines (50.0%) and miss 1" in result.stdout, result.stdout
    assert "| `code_review_graph/mod.py` | 11 |" in result.stdout


def test_a_changed_line_that_looks_like_a_diff_header_is_not_read_as_one(repo: Path) -> None:
    """``++ b/x.py`` in a string shows as ``+++ b/x.py`` in the diff.

    Taken for a header, it would move the untested lines further down onto
    another file, and the check would pass.
    """
    # The first two lines become a string, and eleven lines join at the end.
    text = '"""\n++ b/code_review_graph/other.py\n"""\n' + _source(
        [f"old{n}" for n in range(3, 21)] + [f"new{n}" for n in range(1, 12)]
    )
    _commit(repo, "code_review_graph/mod.py", text)
    _report(repo, {
        "mod.py": dict.fromkeys(range(4, 33), 0),
        "other.py": dict.fromkeys(range(1, 33), 1),
    })
    result = _check(repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "0 of the 11 changed lines (0.0%) and miss 11" in result.stdout
    assert "| `code_review_graph/mod.py` | 22-32 |" in result.stdout
    assert "other.py" not in result.stdout


def test_a_change_outside_the_package_passes(repo: Path) -> None:
    _commit(repo, "docs/new.py", _source([f"n{n}" for n in range(1, 40)]))
    _report(repo, {"mod.py": {1: 1}})
    result = _check(repo)
    assert result.returncode == 0, result.stderr
    assert "changes no line of the package" in result.stdout


def test_a_changed_file_the_report_leaves_out_is_an_error_not_a_pass(repo: Path) -> None:
    _commit(repo, "code_review_graph/unseen.py", _source(["a"]))
    _report(repo, {"mod.py": {1: 1}})
    result = _check(repo)
    assert result.returncode == 2, result.stdout
    assert "no data for code_review_graph/unseen.py," in result.stderr
    assert result.stdout == ""


def test_a_new_file_no_test_loads_is_missed_in_every_folder(repo: Path) -> None:
    """The report comes from a real run with this repository's own settings.

    By default coverage leaves out a file no test loads when its folder has no
    ``__init__.py``, so neither this check nor the 89% floor would see it.
    """
    (repo / "code_review_graph" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "test_mod.py").write_text(
        "from code_review_graph.mod import old1\n\ndef test_old():\n    assert old1 == 1\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "a test")
    new = ("newpkg/mod.py", "assets/my-tool/scripts/tool.py")
    for name in new:
        target = repo / "code_review_graph" / name
        target.parent.mkdir(parents=True)
        target.write_text(_source([f"n{n}" for n in range(1, 31)]), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "two files no test loads")
    # The scratch package has the real one's name; keep its lines out of the
    # coverage report of the suite running this test.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COV", "PYTEST_"))}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_mod.py",
         "--cov=code_review_graph", f"--cov-config={ROOT / 'pyproject.toml'}",
         "--cov-report=xml"],
        cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr

    result = _check(repo)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "0 of the 60 changed lines (0.0%) and miss 60" in result.stdout
    for name in new:
        assert f"| `code_review_graph/{name}` | 1-30 |" in result.stdout


@pytest.mark.parametrize("content", [None, "not xml", "<coverage/>"])
def test_a_missing_or_empty_report_is_an_error_not_a_pass(
    repo: Path, content: str | None
) -> None:
    _commit(repo, "code_review_graph/new.py", _source(["a"]))
    if content is not None:
        (repo / "coverage.xml").write_text(content, encoding="utf-8")
    result = _check(repo)
    assert result.returncode == 2, result.stdout
    assert "::error::" in result.stderr


def test_an_unknown_base_is_an_error_not_a_pass(repo: Path) -> None:
    _report(repo, {"mod.py": {1: 1}})
    result = _check(repo, "--base", "no-such-commit")
    assert result.returncode == 2, result.stdout
    assert "git diff failed" in result.stderr
