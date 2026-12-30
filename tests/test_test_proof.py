"""The ``test-proof`` check catches tests that lean on order or prove nothing.

``scripts/test_proof.py`` runs a pull request's changed test files in random
order, then again on the code as it was. Each test here gives it a small
repository of its own and lets it run pytest for real.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "test_proof.py"

# Stands in for pytest-randomly, which only the CI job installs. Where the real
# one is installed, pytest takes that one for "-p randomly" instead.
SHUFFLE = """\
import random

def pytest_addoption(parser):
    parser.addoption("--randomly-seed", type=int)

def pytest_collection_modifyitems(config, items):
    random.Random(config.getoption("--randomly-seed")).shuffle(items)
"""

# Fails in every order but the written one.
ORDER_MATTERS = """\
import pytest

STARTED = []

@pytest.mark.parametrize("n", range(13))
def test_step(n):
    STARTED.append(n)
    assert STARTED == list(range(n + 1))
"""

# Fails on its second run, whatever the order.
FAILS_NOW_AND_THEN = """\
from pathlib import Path

def test_now_and_then():
    with Path("runs.txt").open("a+") as runs:
        runs.write("x")
        runs.seek(0)
        assert runs.read() != "xx"
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _commit(repo: Path, files: dict[str, str], message: str = "change") -> None:
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", message)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A package with a wrong ``double`` and a test file, committed."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _commit(root, {
        ".gitignore": "__pycache__/\n.pytest_cache/\n",
        "pytest.ini": "[pytest]\nmarkers =\n    browser\n    upgrade\n",
        "code_review_graph/__init__.py": "",
        "code_review_graph/maths.py": "def double(n):\n    return n + 2\n",
        "scripts/tool.py": "NAME = 'old'\n",
        "tests/test_old.py": "def test_old():\n    assert True\n",
    }, "base")
    return root


def _proof(repo: Path, part: str, *args: str) -> subprocess.CompletedProcess[str]:
    plugins = repo.parent / "plugins"
    plugins.mkdir(exist_ok=True)
    (plugins / "randomly.py").write_text(SHUFFLE, encoding="utf-8")
    # The scratch package has the real one's name; keep its lines out of the
    # coverage report of the suite running this test.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COV", "PYTEST_"))}
    env["PYTHONPATH"] = os.pathsep.join([str(repo), str(plugins)])
    return subprocess.run(
        [sys.executable, str(SCRIPT), part, "--workers", "0", "--summary",
         str(repo.parent / "summary.md"), *args],
        cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", check=False,
    )


def _summary(repo: Path) -> str:
    return (repo.parent / "summary.md").read_text(encoding="utf-8")


def test_a_test_that_needs_another_one_first_fails(repo: Path) -> None:
    _commit(repo, {"tests/test_order.py": ORDER_MATTERS})
    in_order = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:randomly", "tests/test_order.py"],
        cwd=repo, capture_output=True, text=True, check=False,
    )
    assert in_order.returncode == 0, in_order.stdout

    result = _proof(repo, "order", "--seed", "11", "--seed", "12", "--seed", "13")
    assert result.returncode == 1, result.stdout + result.stderr
    assert re.findall(r"random order, seed (\d+)", result.stdout) == ["11", "12", "13"]
    assert "Seeds: 11 (fail), 12 (fail), 13 (fail)." in _summary(repo)
    assert "repeat it with --seed 11\n" in result.stdout


def test_a_test_that_fails_only_now_and_then_fails(repo: Path) -> None:
    _commit(repo, {"tests/test_flaky.py": FAILS_NOW_AND_THEN})
    result = _proof(repo, "order", "--seed", "11", "--seed", "12", "--seed", "13")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Seeds: 11 (pass), 12 (fail), 13 (pass)." in _summary(repo)
    assert "repeat it with --seed 12\n" in result.stdout


def test_the_summary_says_which_tests_did_not_run(repo: Path) -> None:
    """A suite with a job of its own skips here, and a skip is not a pass."""
    _commit(repo, {
        "tests/test_gated.py": (
            "import pytest\n"
            "@pytest.mark.parametrize('n', range(3))\n"
            "def test_gated(n):\n    if n:\n        pytest.skip('has its own job')\n"
        ),
        "tests/test_page.py": (
            "import pytest\n@pytest.mark.browser\ndef test_page():\n    assert True\n"
        ),
        "tests/test_runs.py": (
            "import pytest\ndef test_runs():\n    assert True\n"
            "@pytest.mark.xfail(strict=True)\ndef test_known_bug():\n    assert False\n"
        ),
    })
    result = _proof(repo, "order", "--seed", "11")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _summary(repo) == (
        "## Changed tests in random order\n\n"
        "3 changed test file(s). Seeds: 11 (pass).\n\n"
        "2 of 5 tests skipped, so this says nothing about them:\n\n"
        "- `tests/test_gated.py`: 2 of 3 skipped\n\n"
        "Left out here; these have a job of their own:\n\n"
        "- `tests/test_page.py`\n"
    )


@pytest.mark.parametrize(("files", "runs"), [(1, 3), (15, 3), (16, 1)])
def test_changed_files_run_three_times_and_a_large_batch_once(
    repo: Path, files: int, runs: int
) -> None:
    passing = "def test_it():\n    assert True\n"
    _commit(repo, {f"tests/test_new{n}.py": passing for n in range(files)})
    result = _proof(repo, "order")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("random order, seed ") == runs
    assert result.stdout.count(f"{files} passed") == runs
    assert f"{files} changed test file(s)." in _summary(repo)


def test_only_changed_test_files_run(repo: Path) -> None:
    _commit(repo, {
        "tests/fixtures/test_sample.py": "raise SystemExit\n",
        "tests/helper.py": "",
        "code_review_graph/new.py": "",
    })
    result = _proof(repo, "order")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No test file changed." in _summary(repo)
    assert "random order, seed" not in result.stdout


def test_a_changed_file_that_does_not_import_fails(repo: Path) -> None:
    _commit(repo, {"tests/test_broken.py": "import no_such_module\n"})
    assert _proof(repo, "order").returncode == 1


def test_old_code_tells_a_real_regression_test_from_one_that_shows_nothing(repo: Path) -> None:
    _commit(repo, {
        "code_review_graph/maths.py": "def double(n):\n    return n * 2\n",
        "code_review_graph/extra.py": "VALUE = 1\n",
        "scripts/tool.py": "NAME = 'new'\n",
        "tests/test_shows_it.py": (
            "from code_review_graph.maths import double\n"
            "def test_double():\n    assert double(5) == 10\n"
        ),
        "tests/test_shows_nothing.py": (
            "from code_review_graph.maths import double\n"
            "def test_double():\n    assert double(2) == 4\n"
        ),
        "tests/test_new_module.py": (
            "from code_review_graph.extra import VALUE\n"
            "def test_value():\n    assert VALUE == 1\n"
        ),
        "tests/test_script.py": (
            "from pathlib import Path\n"
            "def test_name():\n    assert 'new' in Path('scripts/tool.py').read_text()\n"
        ),
        "tests/test_gated.py": (
            "import pytest\ndef test_gated():\n    pytest.skip('has its own job')\n"
        ),
    })
    result = _proof(repo, "old-code")
    assert result.returncode == 0, result.stdout + result.stderr
    fail, passes, not_run = _summary(repo).split(":\n\n")[1:]
    assert re.findall(r"`(.+)`", fail) == [
        "tests/test_new_module.py", "tests/test_script.py", "tests/test_shows_it.py",
    ]
    assert re.findall(r"`(.+)`", passes) == ["tests/test_shows_nothing.py"]
    assert re.findall(r"`(.+)`", not_run) == ["tests/test_gated.py"]
    # The new code is back afterwards.
    assert _git(repo, "status", "--porcelain") == ""
    assert (repo / "code_review_graph" / "extra.py").is_file()


def test_old_code_brings_back_a_file_the_change_deleted(repo: Path) -> None:
    (repo / "code_review_graph" / "maths.py").unlink()
    _commit(repo, {
        "tests/test_gone.py": (
            "from pathlib import Path\n"
            "def test_gone():\n    assert not Path('code_review_graph/maths.py').exists()\n"
        ),
    })
    assert _proof(repo, "old-code").returncode == 0
    assert "Fail without the change" in _summary(repo)
    assert not (repo / "code_review_graph" / "maths.py").exists()


def test_old_code_is_left_alone_when_only_tests_changed(repo: Path) -> None:
    _commit(repo, {"tests/test_new.py": "def test_new():\n    assert True\n"})
    assert _proof(repo, "old-code").returncode == 0
    assert "Only tests changed" in _summary(repo)


def test_old_code_never_overwrites_work_that_is_not_committed(repo: Path) -> None:
    _commit(repo, {
        "code_review_graph/maths.py": "def double(n):\n    return n * 2\n",
        "tests/test_new.py": "def test_new():\n    assert True\n",
    })
    draft = "def double(n):\n    return n << 1\n"
    (repo / "code_review_graph" / "maths.py").write_text(draft, encoding="utf-8")
    result = _proof(repo, "old-code")
    assert result.returncode == 2
    assert "commit your changes" in result.stderr
    assert (repo / "code_review_graph" / "maths.py").read_text(encoding="utf-8") == draft
