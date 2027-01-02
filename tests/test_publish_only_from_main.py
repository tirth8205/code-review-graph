"""PyPI gets only code that reached ``main`` (crg-4eb.4).

``publish.yml`` runs on any published release, and a release can name a tag
on any branch. A tag cut from ``staging`` or a feature branch would ship code
no promotion ever reviewed. The workflow checks that the tagged commit is one
``main`` itself pointed at before it builds anything.

It also stops before the upload unless the tagged commit is a promotion from
``testing`` that holds the same files as the commit the gate tested, the tag
is the version in ``pyproject.toml``, the promotion gate passed for that
commit, and ``twine check`` accepts the built files. What it installs is held
to exact versions and hashes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

PUBLISH = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "publish.yml"
SCRIPT = PUBLISH.parents[2] / "scripts" / "promotion_gate.py"
PINNED = PUBLISH.parents[1] / "requirements-publish.txt"
LOCK = PUBLISH.parents[2] / "uv.lock"
GATE = "Refuse a tag that is not on main"
CHECKS = "Refuse a release the promotion gate did not pass"
INSTALL = "Install build tools"
BUILD = "Build package"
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
    order = [GATE, CHECKS, INSTALL, BUILD, TWINE, UPLOAD]
    assert [name for name in _names() if name in order] == order
    assert _names()[-1] == UPLOAD, "nothing runs after the upload"


def test_no_check_can_be_skipped_or_forgiven():
    """``if: false`` or ``continue-on-error`` on a check would let the upload go ahead."""
    doc = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))
    for name, job in doc["jobs"].items():
        assert "if" not in job and "continue-on-error" not in job, name
        for step in job["steps"]:
            label = step.get("name", step.get("uses"))
            assert "if" not in step and "continue-on-error" not in step, label
            script = step.get("run", "")
            assert "||" not in script and "set +e" not in script, label
    for step in _steps():
        if step.get("name") in (GATE, CHECKS):
            assert step["run"].startswith("set -euo pipefail\n"), step["name"]


def test_the_job_may_read_the_gate_runs_and_write_nothing():
    doc = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))
    assert doc["permissions"] == {"contents": "read", "actions": "read"}
    assert "permissions" not in doc["jobs"]["publish"]


def test_only_the_upload_holds_the_pypi_token():
    holders = [
        step.get("name") for step in _steps() if "secrets.PYPI_API_TOKEN" in yaml.safe_dump(step)
    ]
    assert holders == [UPLOAD]


def test_the_built_files_are_checked_with_twine():
    (step,) = [s for s in _steps() if s.get("name") == TWINE]
    assert step["run"].split() == ["twine", "check", "--strict", "dist/*"]


# ---------------------------------------------------------------------------
# what the job installs
# ---------------------------------------------------------------------------


def _pinned() -> dict[str, str]:
    """Each package in the pinned file with its version. Every entry must have
    one exact version and at least one hash."""
    text = re.sub(r"\\\n", " ", PINNED.read_text(encoding="utf-8"))
    entries = [line.split() for line in text.splitlines() if line.strip()
               and not line.startswith("#")]
    versions: dict[str, str] = {}
    for first, *rest in entries:
        name, _, version = first.partition("==")
        assert re.fullmatch(r"[A-Za-z0-9._-]+", name), first
        assert re.fullmatch(r"\d[A-Za-z0-9.]*", version), f"{first} names no exact version"
        assert rest, f"{first} has no hash"
        assert [word for word in rest if not re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", word)
                ] == [], first
        assert name not in versions, f"{name} is listed twice"
        versions[name] = version
    return versions


def test_the_job_installs_only_exact_versions_with_hashes():
    (install,) = [s for s in _steps() if s.get("name") == INSTALL]
    assert install["run"].split() == [
        "python", "-I", "-m", "pip", "install", "--require-hashes", "-r",
        ".github/requirements-publish.txt",
    ]
    # No other step installs anything, and the build fetches nothing.
    others = [
        step.get("name") for step in _steps()
        if step.get("name") != INSTALL and re.search(r"\b(pip|pipx|uv)\b", step.get("run", ""))
    ]
    assert others == []
    (build,) = [s for s in _steps() if s.get("name") == BUILD]
    assert build["run"].split() == ["python", "-m", "build", "--no-isolation"]


def test_every_pinned_tool_has_one_version_and_a_hash():
    versions = _pinned()
    assert {"build", "twine", "hatchling"} <= set(versions)
    # The package is built with the versions every other job builds it with.
    locked = {
        package["name"]: package["version"]
        for package in tomllib.loads(LOCK.read_text(encoding="utf-8"))["package"]
    }
    assert versions["build"] == locked["build"]
    assert versions["hatchling"] == locked["hatchling"]


# ---------------------------------------------------------------------------
# the steps' own scripts, on made-up histories
# ---------------------------------------------------------------------------


def _commit(work: Path, name: str, message: str) -> str:
    (work / name).write_text(f"{name}\n", encoding="utf-8")
    _git(work, "add", name)
    _git(work, "commit", "-q", "-m", message)
    return _git(work, "rev-parse", "HEAD")


def _merge(work: Path, into: str, branch: str, message: str) -> str:
    _git(work, "checkout", "-q", into)
    _git(work, "merge", "-q", "--no-ff", "-m", message, branch)
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture()
def promoted(tmp_path: Path) -> dict[str, str]:
    """A clone of an origin with ``main`` and ``testing``, and these tags.

    - ``v1.0.0``: a plain commit on ``main``.
    - ``v1.2.0`` and ``v9.9.9``: a promotion from ``testing``. The version in
      ``pyproject.toml`` is 1.2.0.
    - ``on-testing``: the commit of ``testing`` that was promoted. It is a
      merge commit, and it is in the history of ``main``.
    - ``main-moved``: a promotion made after ``main`` got a commit that
      ``testing`` never had, so its files are not the ones the gate tested.
    - ``not-from-testing``: a merge into ``main`` of a branch that is not
      ``testing``.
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
    _git(work, "tag", "v1.0.0")
    _git(work, "branch", "testing")
    _git(work, "checkout", "-q", "-b", "staging")
    _commit(work, "b.txt", "on staging")
    tested = _merge(work, "testing", "staging", "Promote staging to testing")
    _git(work, "tag", "on-testing")
    _merge(work, "main", "testing", "Promote testing to main")
    _git(work, "tag", "v1.2.0")
    _git(work, "tag", "v9.9.9")
    # main gets a commit of its own, then the next promotion.
    _commit(work, "only-on-main.txt", "straight to main")
    _git(work, "checkout", "-q", "testing")
    tested_later = _commit(work, "c.txt", "on testing")
    _merge(work, "main", "testing", "Promote testing to main again")
    _git(work, "tag", "main-moved")
    # A branch that is not testing, merged into main.
    _git(work, "checkout", "-q", "-b", "hotfix")
    _commit(work, "d.txt", "a fix")
    _merge(work, "main", "hotfix", "Merge hotfix")
    _git(work, "tag", "not-from-testing")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(origin))
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    return {"work": str(clone), "tested": tested, "tested_later": tested_later}


def _gate_runs(commit: str, conclusion: str = "success", **changed: object) -> dict:
    """GitHub's answer when the gate ran once for ``commit``, on ``testing``."""
    return {"total_count": 1, "workflow_runs": [{
        "id": 1, "path": ".github/workflows/promotion-gate.yml", "head_branch": "testing",
        "head_sha": commit, "event": "push", "status": "completed", "conclusion": conclusion,
        "run_started_at": "2026-12-15T20:54:23Z",
        "repository": {"full_name": "owner/name"}, "head_repository": {"full_name": "owner/name"},
        **changed,
    }]}


def _run_checks(
    promoted: dict[str, str], tmp_path: Path, tag: str, gate_runs: object
) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run the step's own script. ``gh`` is a stand-in that gives ``gate_runs``."""
    work = Path(promoted["work"])
    _git(work, "checkout", "-q", "--detach", tag)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    asked = tmp_path / "asked.txt"
    asked.write_text("", encoding="utf-8")
    answer = tmp_path / "answer.json"
    answer.write_text(json.dumps(gate_runs), encoding="utf-8")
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


@needs_git_and_bash
def test_a_release_the_gate_passed_is_published(promoted: dict[str, str], tmp_path: Path):
    assert _run_gate(Path(promoted["work"]), "v1.2.0").returncode == 0
    run, asked = _run_checks(promoted, tmp_path, "v1.2.0", _gate_runs(promoted["tested"]))
    assert run.returncode == 0, run.stdout + run.stderr
    # The gate ran on `testing`, so GitHub is asked about the commit that was
    # promoted, and only about runs of the gate's own workflow file.
    assert asked.strip() == (
        "api repos/owner/name/actions/workflows/promotion-gate.yml/runs"
        f"?head_sha={promoted['tested']}&per_page=100"
    )


@needs_git_and_bash
def test_a_tag_that_is_not_the_version_is_refused(promoted: dict[str, str], tmp_path: Path):
    run, _ = _run_checks(promoted, tmp_path, "v9.9.9", _gate_runs(promoted["tested"]))
    assert run.returncode == 1
    assert "v9.9.9 is not v1.2.0, the version in pyproject.toml" in run.stdout


@needs_git_and_bash
def test_a_release_with_no_gate_run_is_refused(promoted: dict[str, str], tmp_path: Path):
    run, _ = _run_checks(promoted, tmp_path, "v1.2.0", {"total_count": 0, "workflow_runs": []})
    assert run.returncode == 1
    assert "no run of .github/workflows/promotion-gate.yml on `testing`" in run.stdout


@needs_git_and_bash
def test_a_release_whose_gate_failed_is_refused(promoted: dict[str, str], tmp_path: Path):
    run, _ = _run_checks(
        promoted, tmp_path, "v1.2.0", _gate_runs(promoted["tested"], conclusion="failure")
    )
    assert run.returncode == 1
    assert "ended as failure" in run.stdout


@needs_git_and_bash
@pytest.mark.parametrize(
    "changed",
    [
        {"path": ".github/workflows/ci.yml"},
        {"head_branch": "staging", "event": "workflow_dispatch"},
        {"event": "pull_request"},
        {"head_repository": {"full_name": "someone/name"}},
        {"head_sha": "0" * 40},
    ],
    ids=["another workflow", "another branch", "another event", "a fork", "another commit"],
)
def test_a_run_that_is_not_the_gate_on_testing_is_refused(
    promoted: dict[str, str], tmp_path: Path, changed: dict
):
    run, _ = _run_checks(
        promoted, tmp_path, "v1.2.0", _gate_runs(promoted["tested"], **changed)
    )
    assert run.returncode == 1
    assert "no run of .github/workflows/promotion-gate.yml on `testing`" in run.stdout


@needs_git_and_bash
def test_a_tag_on_a_commit_no_promotion_made_is_refused(
    promoted: dict[str, str], tmp_path: Path
):
    run, asked = _run_checks(promoted, tmp_path, "v1.0.0", _gate_runs(promoted["tested"]))
    assert run.returncode == 1
    assert "not a merge commit" in run.stdout
    assert asked == "", "nothing to ask about"


@needs_git_and_bash
def test_a_tag_on_a_commit_that_only_came_in_with_a_merge_is_refused(
    promoted: dict[str, str], tmp_path: Path
):
    """The promoted commit of ``testing`` is in the history of ``main``, and it
    is a merge commit, but ``main`` never pointed at it."""
    clone = Path(promoted["work"])
    _git(clone, "fetch", "-q", "origin", "main")
    _git(clone, "merge-base", "--is-ancestor", "on-testing", "origin/main")
    result = _run_gate(clone, "on-testing")
    assert result.returncode == 1
    assert "which is not on main" in result.stdout
    # The next step refuses it too: what it merged is a commit of `staging`.
    run, asked = _run_checks(promoted, tmp_path, "on-testing", _gate_runs(promoted["tested"]))
    assert run.returncode == 1
    assert "which testing never pointed at" in run.stdout
    assert asked == ""


@needs_git_and_bash
def test_a_promotion_that_does_not_hold_the_tested_files_is_refused(
    promoted: dict[str, str], tmp_path: Path
):
    """``main`` had a commit ``testing`` never had, so the gate tested other files."""
    assert _run_gate(Path(promoted["work"]), "main-moved").returncode == 0
    run, asked = _run_checks(
        promoted, tmp_path, "main-moved", _gate_runs(promoted["tested_later"])
    )
    assert run.returncode == 1
    assert "does not hold the same files" in run.stdout
    assert promoted["tested_later"] in run.stdout
    assert asked == "", "the gate's answer is about other files"


@needs_git_and_bash
def test_a_merge_into_main_that_did_not_come_from_testing_is_refused(
    promoted: dict[str, str], tmp_path: Path
):
    clone = Path(promoted["work"])
    assert _run_gate(clone, "not-from-testing").returncode == 0
    merged = _git(clone, "rev-parse", "not-from-testing^2")
    run, asked = _run_checks(promoted, tmp_path, "not-from-testing", _gate_runs(merged))
    assert run.returncode == 1
    assert "which testing never pointed at" in run.stdout
    assert asked == ""
