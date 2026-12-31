"""``ci-result`` stands for every job in ci.yml, so one required check is enough.

A branch rule names checks one by one. A job nobody adds to the rule can be red
and still let a pull request merge. So ``ci-result`` waits for all of them, and
these tests fail when a new job is left out of it, or has no time limit.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

CI = Path(__file__).parents[1] / ".github" / "workflows" / "ci.yml"
GATE = "ci-result"

# Jobs that may fail without stopping a merge, each with its reason.
ADVISORY = {
    "viz-browser": "downloads a browser and drives a real page, so it fails for outside reasons",
}

# Jobs that do not run every time. Nothing else may be skipped, as `ci-result`
# takes a skipped job for a good one.
ONLY_SOMETIMES = {
    "changed-lines": "github.base_ref == 'staging'",
    "test-proof": "github.base_ref == 'staging'",
}


def _workflow() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _jobs() -> dict[str, dict]:
    return _workflow()["jobs"]


@pytest.mark.parametrize("name", _jobs())
def test_the_job_has_a_time_limit(name: str) -> None:
    limit = _jobs()[name].get("timeout-minutes")
    assert isinstance(limit, int), f"{name} has no timeout-minutes; one hang holds it for 6 hours"
    assert 0 < limit <= 60


def test_every_job_is_under_ci_result_or_advisory() -> None:
    jobs = _jobs()
    needs = jobs[GATE]["needs"]
    assert len(set(needs)) == len(needs)
    assert set(needs) | set(ADVISORY) | {GATE} == set(jobs)
    assert not set(needs) & set(ADVISORY), "a job is either blocking or advisory"


def test_ci_result_always_gives_an_answer() -> None:
    """Without ``always()`` a failed job would skip it, and a skip counts as a pass."""
    gate = _jobs()[GATE]
    assert gate["if"] == "always()"
    assert "continue-on-error" not in gate


def test_no_other_job_can_skip_itself() -> None:
    conditions = {name: job["if"] for name, job in _jobs().items() if "if" in job}
    del conditions[GATE]
    assert conditions == ONLY_SOMETIMES


def test_no_other_step_can_skip_itself() -> None:
    """``!cancelled()`` runs a step more often. Any other condition can hide one."""
    conditions = {
        f"{name}: {step.get('name')}": step["if"]
        for name, job in _jobs().items()
        for step in job["steps"]
        if step.get("if", "${{ !cancelled() }}") != "${{ !cancelled() }}"
    }
    assert conditions == {
        "test: Ask for the extras and the longer checks": "matrix.python-version == '3.13'",
        "test: Keep the coverage report for the changed-lines job":
            "matrix.python-version == '3.13'",
    }


def test_only_the_windows_e2e_leg_may_fail_quietly() -> None:
    jobs = _jobs()
    quiet = {name: job["continue-on-error"] for name, job in jobs.items()
             if "continue-on-error" in job}
    assert quiet == {"e2e": "${{ matrix.os == 'windows-latest' }}"}
    steps = [
        f"{name}: {step.get('name')}"
        for name, job in jobs.items()
        for step in job["steps"]
        if step.get("continue-on-error")
    ]
    assert steps == ["test-proof: Run the changed tests on the old code (reports only)"]


def test_no_command_hides_its_failure() -> None:
    """A line such as ``pytest || true`` is green whatever the tests say."""
    forgiving = [
        f"{name}: {line.strip()}"
        for name, job in _jobs().items()
        for step in job["steps"]
        for line in step.get("run", "").splitlines()
        if "||" in line or "set +e" in line
    ]
    assert forgiving == [
        "viz-browser: || echo \"::warning::Ubuntu packages for Chromium did not install; "
        "using the image's own\""
    ]


def test_the_coverage_floor_never_drops() -> None:
    (command,) = [
        step["run"] for step in _jobs()["test"]["steps"] if "--cov" in step.get("run", "")
    ]
    words = command.split()
    assert "--cov=code_review_graph" in words
    (floor,) = [word for word in words if word.startswith("--cov-fail-under")]
    # Raise this number with the one in ci.yml. Never lower it.
    assert int(floor.removeprefix("--cov-fail-under=")) >= 89


def test_every_job_works_on_a_fork() -> None:
    """A fork's pull request gets a read-only token and no secrets."""
    assert _workflow()["permissions"] == {"contents": "read"}
    assert not re.search(r"\$\{\{[^}]*\bsecrets\b", CI.read_text(encoding="utf-8"))
    assert [name for name, job in _jobs().items() if "permissions" in job] == []


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("jq") is None or shutil.which("bash") is None,
    reason="runs the step's own script, which needs bash and jq",
)
@pytest.mark.parametrize(
    ("results", "code"),
    [
        (["success", "success"], 0),
        (["success", "skipped"], 0),
        (["success", "failure"], 1),
        (["cancelled", "success"], 1),
        (["skipped", "failure", "success"], 1),
        (["success", ""], 1),
    ],
)
def test_the_answer_follows_the_job_results(results: list[str], code: int) -> None:
    (step,) = _jobs()[GATE]["steps"]
    needs = {f"job{n}": {"result": result, "outputs": {}} for n, result in enumerate(results)}
    run = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={"PATH": os.environ["PATH"], "NEEDS": json.dumps(needs)},
        capture_output=True, text=True, check=False,
    )
    assert run.returncode == code, run.stdout + run.stderr
    for n, result in enumerate(results):
        assert f"{result}\tjob{n}" in run.stdout
    assert ("::error::" in run.stdout) is bool(code)
