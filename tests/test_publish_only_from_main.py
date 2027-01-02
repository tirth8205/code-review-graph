"""PyPI gets only code that reached ``main`` (crg-4eb.4).

``publish.yml`` runs on any published release, and a release can name a tag
on any branch. A tag cut from ``staging`` or a feature branch would ship code
no promotion ever reviewed. The workflow now checks the tagged commit is on
``origin/main`` before it builds anything.

It also stops before the upload unless the tag is the version in
``pyproject.toml``, the promotion gate passed for the code that was promoted,
and ``twine check`` accepts the built files.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

PUBLISH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "publish.yml"
SCRIPT = PUBLISH.parents[2] / "scripts" / "promotion_gate.py"
GATE = "Refuse a tag that is not on main"
CHECKS = "Refuse a release the promotion gate did not pass"
TWINE = "Check the built files"
UPLOAD = "Publish to PyPI"

needs_git_and_bash = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None or sys.platform == "win32",
    reason="needs git and bash",
)


def _steps() -> list[dict]:
    doc = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))
    return doc["jobs"]["publish"]["steps"]


def _names() -> list[str]:
    return [step.get("name", step.get("uses", "")) for step in _steps()]


def test_the_check_runs_before_the_build_and_the_upload():
    names = _names()
    assert GATE in names
    assert names.index(GATE) < names.index("Build package")
    assert names.index(GATE) < names.index("Publish to PyPI")


def test_the_checkout_has_the_history_the_check_needs():
    checkout = next(s for s in _steps() if str(s.get("uses", "")).startswith("actions/checkout"))
    assert checkout.get("with", {}).get("fetch-depth") == 0


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture()
def clone(tmp_path: Path) -> Path:
    """A clone of an origin whose ``main`` has one commit and ``staging`` one more."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    _git(work, "add", "a.txt")
    _git(work, "commit", "-q", "-m", "on main")
    _git(work, "tag", "-a", "v1.0.0", "-m", "v1.0.0")
    _git(work, "checkout", "-q", "-b", "staging")
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    _git(work, "add", "b.txt")
    _git(work, "commit", "-q", "-m", "only on staging")
    _git(work, "tag", "-a", "v1.1.0", "-m", "v1.1.0")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(origin))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    return clone


def _run_gate(clone: Path, tag: str) -> subprocess.CompletedProcess[str]:
    _git(clone, "checkout", "-q", "--detach", tag)
    script = next(s for s in _steps() if s.get("name") == GATE)["run"]
    return subprocess.run(
        ["bash", "-c", script], cwd=clone, env={**os.environ, "TAG": tag},
        capture_output=True, text=True, check=False,
    )


@needs_git_and_bash
def test_a_tag_on_main_is_published(clone: Path):
    result = _run_gate(clone, "v1.0.0")
    assert result.returncode == 0, result.stdout + result.stderr


@needs_git_and_bash
def test_a_tag_that_is_not_on_main_is_refused(clone: Path):
    result = _run_gate(clone, "v1.1.0")
    assert result.returncode != 0
    assert "v1.1.0" in result.stdout + result.stderr
    assert "main" in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# the tag, the promotion gate and the built files
# ---------------------------------------------------------------------------


def test_every_check_comes_before_the_upload():
    order = [GATE, CHECKS, "Build package", TWINE, UPLOAD]
    assert [name for name in _names() if name in order] == order
    assert _names()[-1] == UPLOAD, "nothing runs after the upload"


def test_the_job_may_read_checks_and_write_nothing():
    doc = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))
    assert doc["permissions"] == {"contents": "read", "checks": "read"}
    assert "permissions" not in doc["jobs"]["publish"]


def test_only_the_upload_holds_the_pypi_token():
    holders = [
        step.get("name") for step in _steps() if "secrets.PYPI_API_TOKEN" in yaml.safe_dump(step)
    ]
    assert holders == [UPLOAD]


def test_the_built_files_are_checked_with_twine():
    (step,) = [s for s in _steps() if s.get("name") == TWINE]
    assert step["run"].split() == ["twine", "check", "--strict", "dist/*"]


@pytest.fixture()
def promoted(tmp_path: Path) -> dict[str, str]:
    """A checkout whose ``main`` holds one commit and then a promotion from ``testing``.

    ``v1.2.0`` and ``v9.9.9`` are on the promotion's merge commit, ``v1.0.0`` on
    the plain commit before it. The version in ``pyproject.toml`` is 1.2.0.
    """
    work = tmp_path / "work"
    (work / "scripts").mkdir(parents=True)
    _git(work, "init", "-q", "-b", "main")
    (work / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.2.0"\n', encoding="utf-8"
    )
    shutil.copy(SCRIPT, work / "scripts" / "promotion_gate.py")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "on main")
    _git(work, "tag", "-a", "v1.0.0", "-m", "v1.0.0")
    _git(work, "checkout", "-q", "-b", "testing")
    (work / "b.txt").write_text("b\n", encoding="utf-8")
    _git(work, "add", "b.txt")
    _git(work, "commit", "-q", "-m", "on testing")
    tested = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "main")
    _git(work, "merge", "-q", "--no-ff", "-m", "Promote testing to main", "testing")
    _git(work, "tag", "-a", "v1.2.0", "-m", "v1.2.0")
    _git(work, "tag", "-a", "v9.9.9", "-m", "v9.9.9")
    return {"work": str(work), "tested": tested}


def _run_checks(
    promoted: dict[str, str], tmp_path: Path, tag: str, check_runs: object
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the step's own script. ``gh`` is a stand-in that gives ``check_runs``."""
    work = Path(promoted["work"])
    _git(work, "checkout", "-q", "--detach", tag)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    asked = tmp_path / "asked.txt"
    asked.write_text("", encoding="utf-8")
    answer = tmp_path / "answer.json"
    answer.write_text(json.dumps(check_runs), encoding="utf-8")
    for name, body in {
        "gh": f'echo "$*" >> "{asked}"\ncat "{answer}"\n',
        "python": f'exec "{sys.executable}" "$@"\n',
    }.items():
        (bin_dir / name).write_text("#!/bin/bash\n" + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    (step,) = [s for s in _steps() if s.get("name") == CHECKS]
    run = subprocess.run(
        ["bash", "-c", step["run"]], cwd=work,
        env={
            **os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "TAG": tag, "GH_TOKEN": "none", "GITHUB_REPOSITORY": "owner/name",
            "RUNNER_TEMP": str(tmp_path),
        },
        capture_output=True, text=True, check=False,
    )
    return run, asked.read_text(encoding="utf-8")


def _gate_result(conclusion: str) -> dict:
    """GitHub's answer when the gate ran once on the promoted commit."""
    return {"check_runs": [{
        "id": 1, "name": "Gate result", "status": "completed", "conclusion": conclusion,
        "started_at": "2026-12-15T20:54:23Z", "app": {"slug": "github-actions"},
    }]}


@needs_git_and_bash
def test_a_release_the_gate_passed_is_published(promoted: dict[str, str], tmp_path: Path):
    run, asked = _run_checks(promoted, tmp_path, "v1.2.0", _gate_result("success"))
    assert run.returncode == 0, run.stdout + run.stderr
    # The gate ran on `testing`, so its result is on the commit that was promoted.
    assert f"repos/owner/name/commits/{promoted['tested']}/check-runs" in asked
    assert "check_name=Gate%20result" in asked


@needs_git_and_bash
def test_a_tag_that_is_not_the_version_is_refused(promoted: dict[str, str], tmp_path: Path):
    run, _ = _run_checks(promoted, tmp_path, "v9.9.9", _gate_result("success"))
    assert run.returncode == 1
    assert "v9.9.9 is not v1.2.0, the version in pyproject.toml" in run.stdout


@needs_git_and_bash
def test_a_release_with_no_gate_result_is_refused(promoted: dict[str, str], tmp_path: Path):
    run, _ = _run_checks(promoted, tmp_path, "v1.2.0", {"check_runs": []})
    assert run.returncode == 1
    assert "no `Gate result` from GitHub Actions" in run.stdout


@needs_git_and_bash
def test_a_release_whose_gate_failed_is_refused(promoted: dict[str, str], tmp_path: Path):
    run, _ = _run_checks(promoted, tmp_path, "v1.2.0", _gate_result("failure"))
    assert run.returncode == 1
    assert "ended as failure" in run.stdout


@needs_git_and_bash
def test_a_tag_on_a_commit_no_promotion_made_is_refused(
    promoted: dict[str, str], tmp_path: Path
):
    run, asked = _run_checks(promoted, tmp_path, "v1.0.0", _gate_result("success"))
    assert run.returncode == 1
    assert "not a merge commit" in run.stdout
    assert asked == "", "nothing to ask about"
