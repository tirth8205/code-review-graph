"""Rules that every workflow in ``.github/workflows/`` keeps.

- Each action is pinned to a full commit SHA, with its version after it. A tag
  such as ``@v7`` can be moved to other code; a commit cannot.
- Each job has a time limit, so one hang does not hold a runner for six hours.
- A job that runs a pull request's code has no write access and no secret, so
  the code in a pull request cannot use either.
- Every job of a workflow with a schedule runs in the main repository only.

The rules are plain functions, so the tests below also feed them a workflow
that breaks each rule and check that it is caught. After those come the rules
of the nightly, mutation, eval and promote workflows. Many of those tests run
a step's own script, with stand-ins for the programs it calls.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
WORKFLOWS = sorted(WORKFLOW_DIR.glob("*.yml"))
# The composite actions the workflows call. They hold `uses:` lines too.
ACTIONS = sorted((ROOT / ".github" / "actions").glob("*/action.yml"))

MAIN_REPOSITORY = "github.repository == 'tirth8205/code-review-graph'"
# The longest a job on GitHub's own runners may take, in minutes.
LONGEST_JOB = 360
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
PINNED_LINE = re.compile(r"uses:\s+\S+@[0-9a-f]{40} # v\d+\.\d+\.\d+$")

needs_bash = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="runs the step's own script, which needs bash",
)
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="the step's script calls jq")
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="the step's script calls git")


def test_the_step_scripts_are_run_in_ci():
    """The tests marked above skip where bash, jq or git is missing. On the
    Linux runner all three are there, so a skip would go unseen: fail instead."""
    if os.environ.get("GITHUB_ACTIONS") != "true" or sys.platform != "linux":
        return
    assert [tool for tool in ("bash", "jq", "git") if shutil.which(tool) is None] == []


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> set[str]:
    """The events that start a workflow. YAML reads the key ``on`` as ``True``."""
    events = workflow.get("on", workflow.get(True))
    return {events} if isinstance(events, str) else set(events)


def _uses(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                yield value
            else:
                yield from _uses(value)
    elif isinstance(node, list):
        for item in node:
            yield from _uses(item)


# ---------------------------------------------------------------------------
# the rules
# ---------------------------------------------------------------------------


def unpinned_actions(workflow: dict) -> list[str]:
    """Each ``uses:`` that names no full commit. A path in this repository is fine."""
    return [
        used for used in _uses(workflow)
        if not used.startswith("./") and not PINNED.match(used)
    ]


def jobs_without_a_time_limit(workflow: dict) -> list[str]:
    """A limit above GitHub's own is no limit at all."""
    return [
        name for name, job in workflow["jobs"].items()
        if type(job.get("timeout-minutes")) is not int
        or not 0 < job["timeout-minutes"] <= LONGEST_JOB
    ]


def _can_write(permissions: object) -> bool:
    if permissions is None:
        return True  # Not set: the repository's default applies, and it may be write.
    if isinstance(permissions, str):
        return permissions != "read-all"
    return "write" in permissions.values()


def _holds_a_secret(node: object) -> bool:
    """``secrets.GITHUB_TOKEN`` does not count: ``permissions`` says what it may do."""
    text = yaml.safe_dump(node)
    return any(name != ".GITHUB_TOKEN" for name in re.findall(r"\bsecrets\b(\.\w+)?", text))


# These start with this repository's own token and secrets, though anyone can
# set them off with a pull request, a comment or a review.
BASE_TOKEN_EVENTS = {
    "pull_request_target", "workflow_run", "issue_comment",
    "pull_request_review", "pull_request_review_comment",
}
# A script that fetches a pull request's code.
FETCHES_A_PULL_REQUEST = re.compile(
    r"\bgh\s+pr\s+checkout\b|refs/pull/|\bpull/[^/\s]+/(?:head|merge)\b"
)
# A checkout whose `ref` or `repository` is a pull request's.
NAMES_A_PULL_REQUEST = re.compile(
    FETCHES_A_PULL_REQUEST.pattern
    + r"|pull_request\.head|\bhead_ref\b|\bhead_sha\b|\bhead_branch\b|\bhead_repository\b"
)


def _fetches_a_pull_request(job: dict) -> bool:
    for step in job.get("steps", []):
        if FETCHES_A_PULL_REQUEST.search(str(step.get("run", ""))):
            return True
        given = step.get("with") or {}
        if str(step.get("uses", "")).startswith("actions/checkout@") and any(
            NAMES_A_PULL_REQUEST.search(str(given.get(key, ""))) for key in ("ref", "repository")
        ):
            return True
    return False


def _runs_pull_request_code(workflow: dict, job: dict) -> bool:
    """Whether a job runs code that a pull request brought.

    - Every job of a ``pull_request`` workflow does.
    - A job started by ``pull_request_target``, ``workflow_run``, a comment or
      a review does if it checks anything out or calls an action from a
      checkout. Which commit it takes depends on the event, so any checkout
      counts.
    - A job started any way does if its script fetches a pull request
      (``gh pr checkout``, ``refs/pull/...``, ``pull/<n>/head``), or its
      checkout names one in ``ref`` or ``repository``.

    Not caught: a job that downloads a file a pull request's job uploaded and
    then runs it. The rule cannot tell such a file from one that is only read.
    """
    triggers = _triggers(workflow)
    if "pull_request" in triggers:
        return True
    if _fetches_a_pull_request(job):
        return True
    if triggers & BASE_TOKEN_EVENTS:
        return any(used.startswith(("actions/checkout@", "./")) for used in _uses(job))
    return False


def powerful_jobs_that_run_pull_request_code(workflow: dict) -> list[str]:
    found = []
    for name, job in workflow["jobs"].items():
        if not _runs_pull_request_code(workflow, job):
            continue
        if _can_write(job.get("permissions", workflow.get("permissions"))):
            found.append(f"{name}: write access")
        if _holds_a_secret([workflow.get("env"), job]):
            found.append(f"{name}: a secret")
    return found


def scheduled_jobs_that_run_on_a_fork(workflow: dict) -> list[str]:
    """Each job of a scheduled workflow that is not held to the main repository.

    A fork gets the schedule too. The condition must be the repository check
    alone, or ``always() &&`` before it: with anything else joined on, such as
    ``|| true``, the job could run on a fork after all.
    """
    if "schedule" not in _triggers(workflow):
        return []
    allowed = {MAIN_REPOSITORY, f"always() && {MAIN_REPOSITORY}"}
    return [
        name for name, job in workflow["jobs"].items()
        if " ".join(str(job.get("if", "")).split()) not in allowed
    ]


# ---------------------------------------------------------------------------
# every workflow keeps them
# ---------------------------------------------------------------------------


def test_the_workflows_are_found():
    names = {path.name for path in WORKFLOWS}
    assert {"ci.yml", "nightly.yml", "mutation.yml", "publish.yml"} <= names
    assert [path.parent.name for path in ACTIONS] == ["setup"]


@pytest.mark.parametrize("path", [*WORKFLOWS, *ACTIONS], ids=lambda path: path.parent.name
                         if path.name == "action.yml" else path.name)
def test_every_action_is_pinned_to_a_full_commit(path: Path):
    assert unpinned_actions(_load(path)) == []
    # The version after the SHA is what a person reads, and what the weekly
    # dependency pull requests keep up to date.
    lines = [
        line.strip() for line in path.read_text(encoding="utf-8").splitlines()
        if re.search(r"\buses:\s+[^.\s]", line)
    ]
    assert [line for line in lines if not PINNED_LINE.search(line)] == []


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_job_has_a_time_limit(path: Path):
    assert jobs_without_a_time_limit(_load(path)) == []


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_no_job_runs_pull_request_code_with_write_access_or_a_secret(path: Path):
    assert powerful_jobs_that_run_pull_request_code(_load(path)) == []


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_scheduled_job_runs_only_in_the_main_repository(path: Path):
    assert scheduled_jobs_that_run_on_a_fork(_load(path)) == []


def test_three_workflows_have_a_schedule():
    scheduled = {path.name for path in WORKFLOWS if "schedule" in _triggers(_load(path))}
    assert scheduled == {"eval.yml", "mutation.yml", "nightly.yml"}


# ---------------------------------------------------------------------------
# each rule catches a workflow that breaks it
# ---------------------------------------------------------------------------

SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"


def _workflow(on: object, job: dict, **top: object) -> dict:
    return {"on": on, **top, "jobs": {"build": {"runs-on": "ubuntu-latest", **job}}}


@pytest.mark.parametrize(
    "used",
    [
        "actions/checkout@v7",
        "actions/checkout@v7.0.1",
        "actions/checkout@main",
        "actions/checkout@3d3c42e",
        "actions/checkout",
        "docker://alpine:3.20",
    ],
)
def test_an_unpinned_action_is_caught(used: str):
    workflow = _workflow("push", {"timeout-minutes": 5, "steps": [{"uses": used}]})
    assert unpinned_actions(workflow) == [used]


def test_a_pinned_action_and_a_local_one_pass():
    steps = [{"uses": f"actions/checkout@{SHA}"}, {"uses": "./.github/actions/setup"}]
    assert unpinned_actions(_workflow("push", {"steps": steps})) == []


@pytest.mark.parametrize(
    "job",
    [{}, {"timeout-minutes": 0}, {"timeout-minutes": "30"}, {"timeout-minutes": 361},
     {"timeout-minutes": 100000}, {"timeout-minutes": True}],
)
def test_a_job_with_no_time_limit_is_caught(job: dict):
    assert jobs_without_a_time_limit(_workflow("push", job)) == ["build"]
    assert jobs_without_a_time_limit(_workflow("push", {"timeout-minutes": 30})) == []
    assert jobs_without_a_time_limit(_workflow("push", {"timeout-minutes": 360})) == []


@pytest.mark.parametrize(
    ("top", "job", "found"),
    [
        ({"permissions": {"contents": "write"}}, {}, ["build: write access"]),
        ({"permissions": {"contents": "read"}}, {"permissions": {"issues": "write"}},
         ["build: write access"]),
        ({"permissions": "write-all"}, {}, ["build: write access"]),
        # No permissions at all: the repository's default may be write.
        ({}, {}, ["build: write access"]),
        ({"permissions": {"contents": "read"}},
         {"steps": [{"run": "upload", "env": {"TOKEN": "${{ secrets.PYPI_API_TOKEN }}"}}]},
         ["build: a secret"]),
        ({"permissions": {"contents": "read"}, "env": {"KEY": "${{ secrets.KEY }}"}}, {},
         ["build: a secret"]),
        ({"permissions": {"contents": "read"}},
         {"steps": [{"run": "x", "env": {"ALL": "${{ toJSON(secrets) }}"}}]},
         ["build: a secret"]),
    ],
)
def test_a_pull_request_job_with_write_access_or_a_secret_is_caught(
    top: dict, job: dict, found: list[str]
):
    on_a_pull_request = _workflow(["pull_request"], job, **top)
    assert powerful_jobs_that_run_pull_request_code(on_a_pull_request) == found
    # The same job started another way runs this repository's own code.
    assert powerful_jobs_that_run_pull_request_code(_workflow(["push"], job, **top)) == []


def test_a_read_only_pull_request_job_passes():
    job = {"steps": [{"run": "x", "env": {"GH_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}}]}
    workflow = _workflow({"pull_request": None}, job, permissions={"contents": "read"})
    assert powerful_jobs_that_run_pull_request_code(workflow) == []


@pytest.mark.parametrize("event", sorted(BASE_TOKEN_EVENTS))
def test_a_job_with_the_base_token_may_not_fetch_the_pull_request(event: str):
    top = {"permissions": {"pull-requests": "write"}}
    for step in ({"uses": f"actions/checkout@{SHA}"}, {"uses": "./"}):
        workflow = _workflow({event: None}, {"steps": [step]}, **top)
        assert powerful_jobs_that_run_pull_request_code(workflow) == ["build: write access"]
    reads_a_file = _workflow({event: None}, {"steps": [{"run": "gh pr comment"}]}, **top)
    assert powerful_jobs_that_run_pull_request_code(reads_a_file) == []


WRITES = {"permissions": {"pull-requests": "write"}}
READS = {"permissions": {"contents": "read"}}


def test_a_script_that_checks_out_the_pull_request_with_gh_is_caught():
    steps = [{"run": "gh pr checkout ${{ github.event.pull_request.number }}\nmake test"}]
    workflow = _workflow({"pull_request_target": None}, {"steps": steps}, **WRITES)
    assert powerful_jobs_that_run_pull_request_code(workflow) == ["build: write access"]


def test_a_script_that_fetches_the_pull_request_with_git_is_caught():
    steps = [{
        "run": "git fetch origin pull/5/head && git checkout FETCH_HEAD && make test",
        "env": {"KEY": "${{ secrets.DEPLOY_KEY }}"},
    }]
    workflow = _workflow({"pull_request_target": None}, {"steps": steps}, **READS)
    assert powerful_jobs_that_run_pull_request_code(workflow) == ["build: a secret"]
    by_number = [{"run": 'git fetch origin "pull/${PR}/head:pr"'}]
    workflow = _workflow({"pull_request_target": None}, {"steps": by_number}, **WRITES)
    assert powerful_jobs_that_run_pull_request_code(workflow) == ["build: write access"]


def test_a_comment_job_that_checks_out_the_pull_request_is_caught():
    checkout = {
        "uses": f"actions/checkout@{SHA}",
        "with": {"ref": "refs/pull/${{ github.event.issue.number }}/head"},
    }
    workflow = _workflow({"issue_comment": {"types": ["created"]}}, {"steps": [checkout]},
                         **WRITES)
    assert powerful_jobs_that_run_pull_request_code(workflow) == ["build: write access"]


@pytest.mark.parametrize(
    "step",
    [
        {"run": "gh pr checkout 5"},
        {"run": "git fetch origin refs/pull/5/merge"},
        {"uses": f"actions/checkout@{SHA}", "with": {"ref": "refs/pull/5/head"}},
        {"uses": f"actions/checkout@{SHA}",
         "with": {"ref": "${{ github.event.pull_request.head.sha }}"}},
        {"uses": f"actions/checkout@{SHA}", "with": {"ref": "${{ github.head_ref }}"}},
        {"uses": f"actions/checkout@{SHA}",
         "with": {"repository": "${{ github.event.pull_request.head.repo.full_name }}"}},
        {"uses": f"actions/checkout@{SHA}",
         "with": {"ref": "${{ github.event.workflow_run.head_sha }}"}},
    ],
)
def test_a_job_that_fetches_a_pull_request_is_caught_however_it_started(step: dict):
    for event in ("push", "workflow_dispatch", "schedule", "issues"):
        workflow = _workflow({event: None}, {"steps": [step]}, **WRITES)
        assert powerful_jobs_that_run_pull_request_code(workflow) == ["build: write access"]
        assert powerful_jobs_that_run_pull_request_code(
            _workflow({event: None}, {"steps": [step]}, **READS)
        ) == []


@pytest.mark.parametrize(
    "step",
    [
        {"uses": f"actions/checkout@{SHA}"},
        {"uses": f"actions/checkout@{SHA}", "with": {"ref": "main", "fetch-depth": 0}},
        {"run": "gh pr list && gh pr view 5 && gh pr edit 5 --body-file body.md"},
        {"run": "git fetch origin main && git push origin HEAD"},
    ],
)
def test_a_job_that_takes_this_repository_s_own_code_may_write(step: dict):
    workflow = _workflow({"workflow_dispatch": None}, {"steps": [step]}, **WRITES)
    assert powerful_jobs_that_run_pull_request_code(workflow) == []


@pytest.mark.parametrize(
    "condition",
    [
        None,
        "always()",
        f"{MAIN_REPOSITORY} || true",
        f"{MAIN_REPOSITORY} || github.event_name == 'schedule'",
        f"always() || {MAIN_REPOSITORY}",
        f"!({MAIN_REPOSITORY})",
        MAIN_REPOSITORY.replace("==", "!="),
        "github.repository == 'someone/code-review-graph'",
    ],
)
def test_a_scheduled_job_that_can_run_on_a_fork_is_caught(condition: str | None):
    job = {} if condition is None else {"if": condition}
    scheduled = _workflow({"schedule": [{"cron": "1 2 * * *"}], "workflow_dispatch": None}, job)
    assert scheduled_jobs_that_run_on_a_fork(scheduled) == ["build"]
    # A workflow with no schedule does not run on a fork by itself.
    assert scheduled_jobs_that_run_on_a_fork(_workflow({"push": None}, job)) == []


@pytest.mark.parametrize("condition", [MAIN_REPOSITORY, f"always() && {MAIN_REPOSITORY}"])
def test_a_scheduled_job_held_to_the_main_repository_passes(condition: str):
    scheduled = _workflow({"schedule": [{"cron": "1 2 * * *"}]}, {"if": condition})
    assert scheduled_jobs_that_run_on_a_fork(scheduled) == []


# ---------------------------------------------------------------------------
# the nightly run
# ---------------------------------------------------------------------------

NIGHTLY = WORKFLOW_DIR / "nightly.yml"
ISSUE_STEP = "Update the tracking issue"


def _nightly() -> dict:
    return _load(NIGHTLY)


def test_the_nightly_runs_each_night_and_by_hand_and_never_on_a_pull_request():
    workflow = _nightly()
    assert _triggers(workflow) == {"schedule", "workflow_dispatch"}
    (when,) = workflow[True]["schedule"]
    assert re.fullmatch(r"\d+ \d+ \* \* \*", when["cron"]), "once a day"


def _run_step(
    step: dict, tmp_path: Path, env: dict[str, str], programs: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a step's own script with bash. ``programs`` are stand-ins, put first on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (programs or {}).items():
        (bin_dir / name).write_text("#!/bin/bash\n" + body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    return subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"), **env,
        },
        capture_output=True, text=True, check=False, cwd=cwd or tmp_path,
    )


def _step(job: dict, name: str) -> dict:
    (step,) = [step for step in job["steps"] if step.get("name") == name]
    return step


def test_only_the_last_nightly_job_may_write_and_only_to_issues():
    workflow = _nightly()
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert {name: job["permissions"] for name, job in jobs.items() if "permissions" in job} == {
        "report": {"issues": "write"}
    }
    assert list(jobs)[-1] == "report"
    assert set(jobs["report"]["needs"]) == set(jobs) - {"report"}
    assert jobs["report"]["if"] == f"always() && {MAIN_REPOSITORY}"
    # The job that can write uses no action, so it checks nothing out, and it
    # runs none of this repository's code.
    assert list(_uses(jobs["report"])) == []
    scripts = "\n".join(step.get("run", "") for step in jobs["report"]["steps"])
    assert not re.search(r"\b(pytest|python3?|pip|git)\b|scripts/|\./", scripts)


def test_no_nightly_failure_is_forgiven():
    """``continue-on-error`` or ``|| true`` would keep a failing job green."""
    jobs = _nightly()["jobs"]
    for name, job in jobs.items():
        assert "continue-on-error" not in job, name
        for step in job["steps"]:
            assert "continue-on-error" not in step, (name, step.get("name"))
    forgiving = [
        (name, step.get("name"))
        for name, job in jobs.items() for step in job["steps"]
        if "||" in step.get("run", "") or "set +e" in step.get("run", "")
    ]
    # Each of the three runs must go on to the next one. The step after them
    # fails the job if any run failed, and nothing may skip that step.
    assert forgiving == [("random-order", "Run the suite three times, each in another order")]
    steps = jobs["random-order"]["steps"]
    names = [step.get("name") for step in steps]
    report = steps[names.index("Run the suite three times, each in another order") + 1]
    assert "scripts/flaky_report.py" in report["run"]
    assert "if" not in report
    for run in (1, 2, 3):
        assert f"random-order/run-{run}.xml" in report["run"]


@needs_bash
@needs_jq
@pytest.mark.parametrize(
    ("result", "code"),
    [("success", 0), ("failure", 1), ("cancelled", 1), ("skipped", 1)],
)
def test_the_last_nightly_step_fails_unless_every_job_passed(
    tmp_path: Path, result: str, code: int
):
    jobs = _nightly()["jobs"]
    step = jobs["report"]["steps"][-1]
    assert step["name"] == "Fail if a job above did not pass"
    assert "if" not in step
    needs = {name: {"result": "success", "outputs": {}} for name in jobs["report"]["needs"]}
    needs["pip-audit"]["result"] = result
    done = _run_step(step, tmp_path, {"NEEDS": json.dumps(needs)})
    assert done.returncode == code, done.stdout + done.stderr


@needs_bash
@needs_jq
def test_the_nightly_report_names_the_branch_and_each_job(tmp_path: Path):
    jobs = _nightly()["jobs"]
    needs = {name: {"result": "success"} for name in jobs["report"]["needs"]}
    needs["docker-image"]["result"] = "failure"
    done = _run_step(
        _step(jobs["report"], "Write the report"), tmp_path,
        {"NEEDS": json.dumps(needs), "RUN_URL": "https://example.invalid/run",
         "GITHUB_SHA": "abc", "GITHUB_RUN_ID": "7", "GITHUB_EVENT_NAME": "workflow_dispatch",
         "GITHUB_REF_NAME": "some-branch"},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    report = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert report.startswith("## Nightly run on some-branch\n")
    assert "| docker-image | failure |" in report and "| pip-audit | success |" in report
    state = "docker-image=failure newest-versions=success npm-audit=success"
    assert f"<!-- nightly-state: {state} " in report
    assert f"state={state} " in (tmp_path / "output.txt").read_text(encoding="utf-8")


def test_the_nightly_tries_the_newest_versions_on_two_pythons():
    job = _nightly()["jobs"]["newest-versions"]
    assert job["strategy"]["matrix"]["python-version"] == ["3.13", "3.14"]
    assert "./.github/actions/setup" not in list(_uses(job)), "that action installs from the lock"
    (install,) = [step["run"] for step in job["steps"] if "pip install" in step.get("run", "")]
    assert "--upgrade" in install.split()
    assert "-c" not in install.split() and "PIP_CONSTRAINT" not in yaml.safe_dump(job)


def test_the_nightly_runs_the_suite_three_times_in_random_order():
    steps = _nightly()["jobs"]["random-order"]["steps"]
    (runs,) = [step["run"] for step in steps if "--randomly-seed" in step.get("run", "")]
    assert "for run in 1 2 3" in runs
    assert "-p randomly" in runs
    (report,) = [step["run"] for step in steps if "flaky_report.py" in step.get("run", "")]
    assert "GITHUB_STEP_SUMMARY" in report


def test_the_nightly_runs_the_whole_suite_on_macos_and_windows():
    job = _nightly()["jobs"]["other-systems"]
    assert job["strategy"]["matrix"]["os"] == ["macos-latest", "windows-latest"]
    (command,) = [step["run"] for step in job["steps"] if "pytest" in step.get("run", "")]
    assert "tests/" not in command, "the whole suite, not a list of files"


def test_the_nightly_audits_the_packages_and_builds_the_image():
    jobs = _nightly()["jobs"]
    text = {name: yaml.safe_dump(job) for name, job in jobs.items()}
    assert "pip-audit" in text["pip-audit"]
    # Held at one version, so a new release of the tool cannot change the night's answer.
    (setup,) = [step for step in jobs["pip-audit"]["steps"] if step.get("id") == "setup"]
    assert re.fullmatch(r"pip-audit==\d+\.\d+\.\d+", setup["with"]["packages"])
    assert "npm audit" in text["npm-audit"]
    assert "docker build" in text["docker-image"]
    assert "-m corpus" in text["outside-repositories"]


# The holes the audit leaves out, and the step that reads the list.
AUDIT_IGNORE = ROOT / ".github" / "pip-audit-ignore.txt"
AUDIT_STEP = "Look up every locked version"
# Fails, as pip-audit does, when a hole in $FOUND is not named by --ignore-vuln.
FAKE_PIP_AUDIT = """
echo "$*" >> "$CALLS"
ignored=" "
while [ $# -gt 0 ]; do
  if [ "$1" = "--ignore-vuln" ]; then ignored="$ignored$2 "; shift; fi
  shift
done
for id in $FOUND; do
  case "$ignored" in *" $id "*) ;; *) echo "found $id"; exit 1 ;; esac
done
"""


def _ignored() -> list[tuple[str, str, str]]:
    """Each entry of the list: the advisory's id, the day to look again, the reason."""
    entries = []
    for line in AUDIT_IGNORE.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            advisory, again, reason = line.split(" ", 2)
            entries.append((advisory, again, reason))
    return entries


def _run_audit(
    tmp_path: Path, found: str, today: str, ignore_list: str | None = None
) -> tuple[int, str]:
    """Run the audit step's own script. ``ignore_list`` stands in for the real list."""
    cwd = ROOT
    if ignore_list is not None:
        cwd = tmp_path / "checkout"
        (cwd / ".github").mkdir(parents=True)
        (cwd / ".github" / "pip-audit-ignore.txt").write_text(ignore_list, encoding="utf-8")
    calls = tmp_path / "calls.txt"
    calls.write_text("", encoding="utf-8")
    done = _run_step(
        _step(_nightly()["jobs"]["pip-audit"], AUDIT_STEP), tmp_path,
        {"LOCKED": "constraints.txt", "CALLS": str(calls), "FOUND": found, "TODAY": today},
        programs={"pip-audit": FAKE_PIP_AUDIT, "date": 'echo "$TODAY"\n'}, cwd=cwd,
    )
    return done.returncode, calls.read_text(encoding="utf-8") + done.stdout + done.stderr


def test_each_hole_the_audit_leaves_out_has_a_reason_and_a_day_to_look_again():
    entries = _ignored()
    assert entries, "the list is there to be read, even when it is empty of holes"
    for advisory, again, reason in entries:
        assert re.fullmatch(r"(CVE-\d{4}-\d+|GHSA(-[0-9a-z]{4}){3}|PYSEC-\d{4}-\d+)", advisory)
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", again), advisory
        assert len(reason.split()) >= 5, f"{advisory} needs a reason a person can check"
    assert len({advisory for advisory, _, _ in entries}) == len(entries)
    assert AUDIT_IGNORE.read_text(encoding="utf-8").endswith("\n"), "the last line must be read"


@needs_bash
class TestTheAuditList:
    def test_a_hole_on_the_list_passes(self, tmp_path: Path):
        found = " ".join(advisory for advisory, _, _ in _ignored())
        code, said = _run_audit(tmp_path, found, today="2027-01-02")
        assert code == 0, said
        for advisory, _, _ in _ignored():
            assert f"--ignore-vuln {advisory}" in said

    def test_a_hole_that_is_not_on_the_list_fails(self, tmp_path: Path):
        listed = " ".join(advisory for advisory, _, _ in _ignored())
        code, said = _run_audit(tmp_path, f"{listed} CVE-2099-0001", today="2027-01-02")
        assert code == 1
        assert "found CVE-2099-0001" in said

    def test_a_hole_is_reported_again_from_the_day_to_look_again(self, tmp_path: Path):
        listed = "# a comment\n\nCVE-2099-0001 2027-03-01 no fixed release yet, eval only\n"
        assert _run_audit(tmp_path, "CVE-2099-0001", "2027-02-28", listed)[0] == 0
        (tmp_path / "checkout" / ".github" / "pip-audit-ignore.txt").unlink()
        (tmp_path / "checkout" / ".github").rmdir()
        (tmp_path / "checkout").rmdir()
        code, said = _run_audit(tmp_path, "CVE-2099-0001", "2027-03-01", listed)
        assert code == 1
        assert "CVE-2099-0001 was to be looked at again on 2027-03-01" in said
        assert "--ignore-vuln" not in said

    def test_an_empty_list_leaves_nothing_out(self, tmp_path: Path):
        code, said = _run_audit(tmp_path, "", "2027-01-02", "# nothing\n")
        assert code == 0, said
        assert "--ignore-vuln" not in said
        assert "--requirement constraints.txt" in said

    def test_the_step_fails_when_the_audit_fails(self):
        step = _step(_nightly()["jobs"]["pip-audit"], AUDIT_STEP)
        assert step["run"].startswith("set -euo pipefail\n")
        assert "if" not in step


FAKE_GH_ISSUES = """
echo "$*" >> "$CALLS"
if [ "$1 $2" = "issue list" ]; then cat "$ISSUES"; fi
if [ "$1 $2" = "issue create" ]; then echo "https://example.invalid/issues/9"; fi
"""
# How gh names the identity a workflow's own token writes as.
WORKFLOW = {"login": "app/github-actions", "is_bot": True}
OUTSIDER = {"login": "someone", "is_bot": False}


def _run_issue_step(tmp_path: Path, issues: str, state: str) -> tuple[int, list[str]]:
    """Run the step's own script with a ``gh`` that only writes down its calls.

    The stand-in gives every issue in ``issues``, whoever wrote it, so the
    script's own check of the author is what these tests see.
    """
    step = _step(_nightly()["jobs"]["report"], ISSUE_STEP)
    calls = tmp_path / "calls.txt"
    calls.write_text("", encoding="utf-8")
    listed = tmp_path / "issues.json"
    listed.write_text(issues, encoding="utf-8")
    (tmp_path / "report.md").write_text("report\n", encoding="utf-8")
    run = _run_step(
        step, tmp_path,
        {"CALLS": str(calls), "ISSUES": str(listed), "TITLE": step["env"]["TITLE"],
         "AUTHOR": step["env"]["AUTHOR"], "STATE": state, "GH_TOKEN": "none"},
        programs={"gh": FAKE_GH_ISSUES},
    )
    return run.returncode, calls.read_text(encoding="utf-8").splitlines()


@needs_bash
@needs_jq
class TestTheTrackingIssue:
    TITLE = "Nightly run on staging"

    def _listed(self, *issues: tuple) -> str:
        return json.dumps([
            {"number": number, "title": title, "author": author[0] if author else WORKFLOW,
             "body": f"old report\n\n<!-- nightly-state: {state} -->\n"}
            for number, title, state, *author in issues
        ])

    def test_the_title_is_fixed_and_the_issue_is_about_staging(self):
        step = _step(_nightly()["jobs"]["report"], ISSUE_STEP)
        assert step["env"]["TITLE"] == self.TITLE
        assert step["env"]["AUTHOR"] == WORKFLOW["login"]
        assert "${{" not in step["env"]["TITLE"] + step["env"]["AUTHOR"]
        # A run started by hand on another branch leaves the issue alone.
        assert step["if"] == "github.ref == 'refs/heads/staging'"

    def test_the_first_run_opens_the_issue(self, tmp_path: Path):
        code, calls = _run_issue_step(tmp_path, "[]", "docker-image=success")
        assert code == 0
        assert [call.split()[:2] for call in calls] == [["issue", "list"], ["issue", "create"]]
        assert f"--title {self.TITLE}" in calls[1]

    def test_gh_is_asked_for_the_workflow_s_own_issues(self, tmp_path: Path):
        _, calls = _run_issue_step(tmp_path, "[]", "docker-image=success")
        assert "--author app/github-actions" in calls[0]
        assert "--json number,title,body,author" in calls[0]
        assert "--state open" in calls[0]

    def test_the_same_result_updates_the_issue_and_says_nothing(self, tmp_path: Path):
        listed = self._listed((7, self.TITLE, "docker-image=success"))
        code, calls = _run_issue_step(tmp_path, listed, "docker-image=success")
        assert code == 0
        assert [call.split()[:3] for call in calls] == [
            ["issue", "list", "--state"], ["issue", "edit", "7"],
        ]

    def test_a_changed_result_updates_the_issue_and_adds_a_comment(self, tmp_path: Path):
        listed = self._listed((7, self.TITLE, "docker-image=success"))
        code, calls = _run_issue_step(tmp_path, listed, "docker-image=failure")
        assert code == 0
        assert [call.split()[:3] for call in calls] == [
            ["issue", "list", "--state"], ["issue", "edit", "7"], ["issue", "comment", "7"],
        ]

    def test_an_issue_with_another_title_is_left_alone(self, tmp_path: Path):
        listed = self._listed((3, f"{self.TITLE} is noisy", "docker-image=success"))
        code, calls = _run_issue_step(tmp_path, listed, "docker-image=success")
        assert code == 0
        assert [call.split()[:2] for call in calls] == [["issue", "list"], ["issue", "create"]]

    def test_an_older_issue_by_someone_else_is_ignored(self, tmp_path: Path):
        """Its state line says `failure`, to hide a change from success to failure."""
        listed = self._listed(
            (3, self.TITLE, "docker-image=failure", OUTSIDER),
            (7, self.TITLE, "docker-image=success"),
        )
        code, calls = _run_issue_step(tmp_path, listed, "docker-image=failure")
        assert code == 0
        assert [call.split()[:3] for call in calls] == [
            ["issue", "list", "--state"], ["issue", "edit", "7"], ["issue", "comment", "7"],
        ]

    @pytest.mark.parametrize(
        "author",
        [OUTSIDER, {"login": "app/some-other-app", "is_bot": True},
         # A person may not pass as the workflow by a name that looks like it.
         {"login": "app/github-actions", "is_bot": False}, {"login": "github-actions"}, {}],
    )
    def test_with_only_someone_else_s_issue_a_new_one_is_opened(
        self, tmp_path: Path, author: dict
    ):
        listed = self._listed((3, self.TITLE, "docker-image=success", author))
        code, calls = _run_issue_step(tmp_path, listed, "docker-image=success")
        assert code == 0
        assert [call.split()[:2] for call in calls] == [["issue", "list"], ["issue", "create"]]


# ---------------------------------------------------------------------------
# the weekly mutation run
# ---------------------------------------------------------------------------

MUTATION = WORKFLOW_DIR / "mutation.yml"
GUARDS = [
    "code_review_graph/http_origin_guard.py",
    "code_review_graph/tools/_common.py",
    "code_review_graph/locking.py",
    "code_review_graph/multi_worktree.py",
    "code_review_graph/git_runner.py",
]


def test_the_mutation_run_is_weekly_or_by_hand():
    workflow = _load(MUTATION)
    assert _triggers(workflow) == {"schedule", "workflow_dispatch"}
    (when,) = workflow[True]["schedule"]
    assert re.fullmatch(r"\d+ \d+ \* \* [0-6]", when["cron"]), "once a week"
    assert workflow["permissions"] == {"contents": "read"}


def test_each_guard_module_has_a_mutation_job_of_two_hours_at_most():
    (job,) = _load(MUTATION)["jobs"].values()
    legs = job["strategy"]["matrix"]["include"]
    assert [leg["module"] for leg in legs] == GUARDS
    assert job["strategy"]["fail-fast"] is False
    assert job["timeout-minutes"] == 120
    assert MAIN_REPOSITORY in job["if"]
    for leg in legs:
        assert (ROOT / leg["module"]).is_file()
        tests = leg["tests"].split()
        assert tests, leg["module"]
        assert [path for path in tests if not (ROOT / path).is_file()] == []


def _mutation_job() -> dict:
    (job,) = _load(MUTATION)["jobs"].values()
    return job


def test_the_mutation_run_skips_type_hint_changes_and_unchanged_modules():
    text = MUTATION.read_text(encoding="utf-8")
    assert "core/ReplaceBinaryOperator_BitOr_.*" in text
    job = _mutation_job()
    (changed,) = [step for step in job["steps"] if step.get("id") == "changed"]
    assert "if" not in changed
    later = job["steps"][job["steps"].index(changed) + 1:]
    assert later
    assert [step.get("name") for step in later if "steps.changed.outputs.run == 'true'" not in
            str(step.get("if", ""))] == []


MODULE = "pkg/guard.py"
TESTS = "tests/test_guard.py tests/test_guard_more.py"


@pytest.fixture()
def guarded(tmp_path: Path) -> Path:
    """A repository whose guard module and its tests were last changed a month ago."""
    repo = tmp_path / "repo"
    for name in (MODULE, *TESTS.split(), "pkg/other.py"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("x = 1\n", encoding="utf-8")
    _git_at(repo, 30, "init", "-q", "-b", "staging")
    _git_at(repo, 30, "add", ".")
    _git_at(repo, 30, "commit", "-q", "-m", "a month ago")
    return repo


def _git_at(repo: Path, days_ago: int, *args: str) -> None:
    """Run git as if it were ``days_ago`` days ago, so a commit gets that date."""
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(timespec="seconds")
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
             "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
             "GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when},
    )


def _change(repo: Path, name: str, days_ago: int) -> None:
    (repo / name).write_text(f"x = 'changed {days_ago} days ago'\n", encoding="utf-8")
    _git_at(repo, days_ago, "add", name)
    _git_at(repo, days_ago, "commit", "-q", "-m", f"change {name}")


def _asked_to_run(repo: Path, tmp_path: Path, event: str = "schedule", asked: str = "") -> str:
    """Run the step's own script in ``repo`` and give the answer it wrote."""
    (changed,) = [step for step in _mutation_job()["steps"] if step.get("id") == "changed"]
    done = _run_step(
        changed, tmp_path,
        {"GITHUB_EVENT_NAME": event, "ASKED": asked, "NAME": "guard.py", "MODULE": MODULE,
         "TESTS": TESTS},
        cwd=repo,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    (answer,) = (tmp_path / "output.txt").read_text(encoding="utf-8").splitlines()
    (tmp_path / "output.txt").unlink()
    return answer


@needs_bash
@needs_git
class TestWhichModulesTheMutationRunTakes:
    def test_a_module_last_changed_a_month_ago_is_not_run(self, guarded: Path, tmp_path: Path):
        assert _asked_to_run(guarded, tmp_path) == "run=false"
        summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
        assert "guard.py: not run" in summary

    def test_a_module_changed_this_week_is_run(self, guarded: Path, tmp_path: Path):
        _change(guarded, MODULE, 2)
        assert _asked_to_run(guarded, tmp_path) == "run=true"

    @pytest.mark.parametrize("test_file", TESTS.split())
    def test_a_module_whose_test_changed_this_week_is_run(
        self, guarded: Path, tmp_path: Path, test_file: str
    ):
        _change(guarded, test_file, 6)
        assert _asked_to_run(guarded, tmp_path) == "run=true"

    def test_a_change_to_another_file_this_week_does_not_count(
        self, guarded: Path, tmp_path: Path
    ):
        _change(guarded, "pkg/other.py", 1)
        assert _asked_to_run(guarded, tmp_path) == "run=false"

    def test_a_change_nine_days_ago_is_too_old(self, guarded: Path, tmp_path: Path):
        _change(guarded, MODULE, 9)
        assert _asked_to_run(guarded, tmp_path) == "run=false"

    @pytest.mark.parametrize(
        ("asked", "answer"),
        [("all", "run=true"), ("guard.py", "run=true"), ("locking.py", "run=false")],
    )
    def test_a_run_by_hand_takes_the_module_asked_for_changed_or_not(
        self, guarded: Path, tmp_path: Path, asked: str, answer: str
    ):
        assert _asked_to_run(guarded, tmp_path, "workflow_dispatch", asked) == answer

    def test_a_run_by_hand_leaves_a_changed_module_out_when_another_is_asked_for(
        self, guarded: Path, tmp_path: Path
    ):
        _change(guarded, MODULE, 2)
        assert _asked_to_run(guarded, tmp_path, "workflow_dispatch", "locking.py") == "run=false"

    def test_the_module_a_person_may_ask_for_is_one_of_the_jobs(self):
        workflow = _load(MUTATION)
        options = workflow[True]["workflow_dispatch"]["inputs"]["module"]["options"]
        names = [leg["name"] for leg in _mutation_job()["strategy"]["matrix"]["include"]]
        assert options == ["all", *names]


def _result(worker: str | None, test: str | None = None, line: int = 1) -> str:
    """One line of ``cosmic-ray dump``: a change, and what became of it."""
    job = {"job_id": f"j{line}", "mutations": [{
        "module_path": MODULE, "operator_name": "core/NumberReplacer", "occurrence": 0,
        "start_pos": [line, 4], "end_pos": [line, 5], "definition_name": "check",
    }]}
    outcome = None if worker is None else {"worker_outcome": worker, "test_outcome": test}
    return json.dumps([job, outcome])


@needs_bash
@needs_jq
def test_the_mutation_report_counts_each_kind_and_passes_with_a_survivor(tmp_path: Path):
    results = "\n".join([
        _result("skipped"),
        _result("normal", "killed", 2), _result("normal", "killed", 3),
        _result("normal", "survived", 41),
        _result("normal", "incompetent", 5),
        _result(None, line=6), _result(None, line=7), _result(None, line=8),
    ])
    (tmp_path / "mutation").mkdir()
    (tmp_path / "results.txt").write_text(results + "\n", encoding="utf-8")
    step = _step(_mutation_job(), "Write the report")
    done = _run_step(
        step, tmp_path, {"NAME": "guard.py", "MODULE": MODULE},
        programs={"cosmic-ray": f'cat "{tmp_path}/results.txt"\n',
                  "cr-report": 'echo "a survivor, as a diff"\n'},
    )
    # A survivor is for a person to read. It never fails the run.
    assert done.returncode == 0, done.stdout + done.stderr
    summary = (tmp_path / "summary.md").read_text(encoding="utf-8")
    for row in ("| Listed | 8 |", "| Left out (type hints) | 1 |", "| Caught by a test | 2 |",
                "| Survived | 1 |", "| Would not run | 1 |",
                "| Not tried in the time allowed | 3 |"):
        assert row in summary, row
    assert "- line 41, in `check`: core/NumberReplacer, occurrence 0" in summary
    assert summary.count("- line ") == 1
    survivors = (tmp_path / "mutation" / "survivors.txt").read_text(encoding="utf-8")
    assert survivors == "a survivor, as a diff\n"


def test_no_mutation_step_fails_for_a_survivor():
    """The steps stop the job only when the tool itself breaks."""
    steps = _mutation_job()["steps"]
    assert "continue-on-error" not in _mutation_job()
    assert [step.get("name") for step in steps if "continue-on-error" in step] == []
    scripts = "\n".join(step.get("run", "") for step in steps)
    assert "survived" in scripts
    assert not re.search(r"survived.*exit 1|--fail|cr-rate", scripts)


# ---------------------------------------------------------------------------
# the weekly eval and the promotion pull request
# ---------------------------------------------------------------------------


def test_the_weekly_eval_can_go_red():
    workflow = _load(WORKFLOW_DIR / "eval.yml")
    assert _triggers(workflow) == {"schedule", "workflow_dispatch"}
    forgiving = [
        line.strip()
        for job in workflow["jobs"].values()
        for step in job["steps"]
        for line in step.get("run", "").splitlines()
        if "||" in line or "set +e" in line
    ]
    assert forgiving == []
    for name, job in workflow["jobs"].items():
        assert "continue-on-error" not in job, name
        assert [step.get("name") for step in job["steps"] if "continue-on-error" in step] == []
        # The step that runs the benchmarks is never skipped.
        (run,) = [step for step in job["steps"] if "code-review-graph eval" in step.get("run", "")]
        assert "if" not in run


PROMOTE_STEP = "Open or update the promotion PR"
NOTE_TEMPLATE = "### QA note\n\nFill this in.\n\n- Who tried it:\n"
# `gh pr list` and `gh pr view` are asked with --jq, so they print the value alone.
FAKE_GH_PROMOTE = """
echo "$*" >> "$CALLS"
case "$1 $2" in
  "pr list") cat "$EXISTING" ;;
  "pr view")
    if [ -n "${VIEW_FAILS:-}" ]; then echo "gh: HTTP 502" >&2; exit 1; fi
    cat "$OLD_BODY" ;;
  "pr edit"|"pr create")
    while [ $# -gt 0 ]; do
      if [ "$1" = "--body-file" ]; then cp "$2" "$SENT"; fi
      shift
    done ;;
esac
"""


def _promote(
    tmp_path: Path, existing: str, old_body: str = "", view_fails: bool = False
) -> tuple[int, list[str], str | None]:
    """Run the step's own script. Gives its exit code, gh's calls and the body it sent."""
    workflow = _load(WORKFLOW_DIR / "promote.yml")
    step = _step(workflow["jobs"]["open-pr"], PROMOTE_STEP)
    for name, text in {
        "body.md": "## Promote `staging` -> `testing`\n\n### Included\n\n- abc fix\n\n",
        "qa-note.md": NOTE_TEMPLATE, "existing.txt": existing, "old-body.md": old_body,
        "calls.txt": "",
    }.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    sent = tmp_path / "sent.md"
    done = _run_step(
        step, tmp_path,
        {"CALLS": str(tmp_path / "calls.txt"), "EXISTING": str(tmp_path / "existing.txt"),
         "OLD_BODY": str(tmp_path / "old-body.md"), "SENT": str(sent), "GH_TOKEN": "none",
         "HEAD": "staging", "BASE": "testing", "VIEW_FAILS": "1" if view_fails else ""},
        programs={"gh": FAKE_GH_PROMOTE},
    )
    calls = [" ".join(call.split()[:2]) for call in
             (tmp_path / "calls.txt").read_text(encoding="utf-8").splitlines()]
    return done.returncode, calls, sent.read_text(encoding="utf-8") if sent.exists() else None


@needs_bash
class TestThePromotionPullRequest:
    WRITTEN = "### QA note\n\n- Who tried it: Asha\n- What they tried: a build on Windows\n"

    def test_a_new_pull_request_gets_the_empty_note(self, tmp_path: Path):
        code, calls, sent = _promote(tmp_path, existing="")
        assert code == 0
        assert calls == ["pr list", "pr create"]
        assert sent is not None and sent.endswith(NOTE_TEMPLATE)
        assert sent.startswith("## Promote `staging` -> `testing`")

    def test_a_note_a_person_wrote_is_kept(self, tmp_path: Path):
        old = "## Promote `staging` -> `testing`\n\n- old list\n\n" + self.WRITTEN
        code, calls, sent = _promote(tmp_path, existing="41\n", old_body=old)
        assert code == 0
        assert calls == ["pr list", "pr view", "pr edit"]
        assert sent is not None and sent.endswith(self.WRITTEN)
        assert "- abc fix" in sent and "- old list" not in sent
        assert sent.count("### QA note") == 1

    def test_an_old_pull_request_with_no_note_gets_the_empty_one(self, tmp_path: Path):
        code, calls, sent = _promote(tmp_path, existing="41\n", old_body="## Promote\n\n- old\n")
        assert code == 0
        assert calls == ["pr list", "pr view", "pr edit"]
        assert sent is not None and sent.endswith(NOTE_TEMPLATE)

    def test_the_step_stops_when_the_pull_request_cannot_be_read(self, tmp_path: Path):
        """Going on would write the empty note over the one a person wrote."""
        code, calls, sent = _promote(tmp_path, existing="41\n", view_fails=True)
        assert code != 0
        assert calls == ["pr list", "pr view"]
        assert sent is None, "nothing was written to the pull request"


def test_the_promotion_pull_request_asks_for_a_qa_note():
    workflow = _load(WORKFLOW_DIR / "promote.yml")
    steps = {step.get("name"): step.get("run", "") for step in workflow["jobs"]["open-pr"]["steps"]}
    body = steps["Build PR body from the commits being promoted"]
    assert "### QA note" in body
    for asked in ("Who tried it", "What they tried", "On which system"):
        assert asked in body
