"""Rules that every workflow in ``.github/workflows/`` keeps.

- Each action is pinned to a full commit SHA, with its version after it. A tag
  such as ``@v7`` can be moved to other code; a commit cannot.
- Each job has a time limit, so one hang does not hold a runner for six hours.
- A job that runs a pull request's code has no write access and no secret, so
  the code in a pull request cannot use either.

The rules are plain functions, so the tests below also feed them a workflow
that breaks each rule and check that it is caught. After those come the rules
of the nightly, mutation, eval and promote workflows.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
WORKFLOWS = sorted(WORKFLOW_DIR.glob("*.yml"))
# The composite actions the workflows call. They hold `uses:` lines too.
ACTIONS = sorted((ROOT / ".github" / "actions").glob("*/action.yml"))

MAIN_REPOSITORY = "github.repository == 'tirth8205/code-review-graph'"
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
PINNED_LINE = re.compile(r"uses:\s+\S+@[0-9a-f]{40} # v\d+\.\d+\.\d+$")

needs_bash = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="runs the step's own script, which needs bash",
)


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
    return [
        name for name, job in workflow["jobs"].items()
        if type(job.get("timeout-minutes")) is not int or job["timeout-minutes"] <= 0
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


def _runs_pull_request_code(workflow: dict, job: dict) -> bool:
    triggers = _triggers(workflow)
    if "pull_request" in triggers:
        return True
    if triggers & {"pull_request_target", "workflow_run"}:
        # These start with the base repository's own token. They run the pull
        # request's code only if they fetch it or call an action from a checkout.
        return any(
            used.startswith(("actions/checkout@", "./")) for used in _uses(job)
        )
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


@pytest.mark.parametrize("job", [{}, {"timeout-minutes": 0}, {"timeout-minutes": "30"}])
def test_a_job_with_no_time_limit_is_caught(job: dict):
    assert jobs_without_a_time_limit(_workflow("push", job)) == ["build"]
    assert jobs_without_a_time_limit(_workflow("push", {"timeout-minutes": 30})) == []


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


@pytest.mark.parametrize("event", ["pull_request_target", "workflow_run"])
def test_a_job_with_the_base_token_may_not_fetch_the_pull_request(event: str):
    top = {"permissions": {"pull-requests": "write"}}
    for step in ({"uses": f"actions/checkout@{SHA}"}, {"uses": "./"}):
        workflow = _workflow({event: None}, {"steps": [step]}, **top)
        assert powerful_jobs_that_run_pull_request_code(workflow) == ["build: write access"]
    reads_a_file = _workflow({event: None}, {"steps": [{"run": "gh pr comment"}]}, **top)
    assert powerful_jobs_that_run_pull_request_code(reads_a_file) == []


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


def test_every_nightly_job_runs_only_in_the_main_repository():
    """A fork gets the schedule too. Its runs would only cost its owner minutes."""
    conditions = {name: job.get("if", "") for name, job in _nightly()["jobs"].items()}
    elsewhere = [name for name, condition in conditions.items() if MAIN_REPOSITORY not in condition]
    assert elsewhere == []


def test_only_the_last_nightly_job_may_write_and_only_to_issues():
    workflow = _nightly()
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert {name: job["permissions"] for name, job in jobs.items() if "permissions" in job} == {
        "report": {"contents": "read", "issues": "write"}
    }
    assert list(jobs)[-1] == "report"
    assert set(jobs["report"]["needs"]) == set(jobs) - {"report"}
    assert jobs["report"]["if"] == f"always() && {MAIN_REPOSITORY}"
    # The job that can write runs none of this repository's code.
    assert [used for used in _uses(jobs["report"]) if used.startswith("./")] == []
    assert not any("pytest" in step.get("run", "") for step in jobs["report"]["steps"])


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
    assert "npm audit" in text["npm-audit"]
    assert "docker build" in text["docker-image"]
    assert "-m corpus" in text["outside-repositories"]


def _run_issue_step(tmp_path: Path, issues: str, state: str) -> tuple[int, list[str]]:
    """Run the step's own script with a ``gh`` that only writes down its calls."""
    (step,) = [s for s in _nightly()["jobs"]["report"]["steps"] if s.get("name") == ISSUE_STEP]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls.txt"
    calls.write_text("", encoding="utf-8")
    fake = bin_dir / "gh"
    fake.write_text(
        "#!/bin/bash\n"
        'echo "$*" >> "$CALLS"\n'
        'if [ "$1 $2" = "issue list" ]; then cat "$ISSUES"; fi\n'
        'if [ "$1 $2" = "issue create" ]; then echo "https://example.invalid/issues/7"; fi\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    listed = tmp_path / "issues.json"
    listed.write_text(issues, encoding="utf-8")
    (tmp_path / "report.md").write_text("report\n", encoding="utf-8")
    run = subprocess.run(
        ["bash", "-c", step["run"]],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "CALLS": str(calls), "ISSUES": str(listed), "RUNNER_TEMP": str(tmp_path),
            "TITLE": step["env"]["TITLE"], "STATE": state, "GH_TOKEN": "none",
        },
        capture_output=True, text=True, check=False, cwd=tmp_path,
    )
    return run.returncode, calls.read_text(encoding="utf-8").splitlines()


@needs_bash
@pytest.mark.skipif(shutil.which("jq") is None, reason="the step reads the issue list with jq")
class TestTheTrackingIssue:
    TITLE = "Nightly run on staging"

    def _listed(self, *issues: tuple[int, str, str]) -> str:
        return json.dumps([
            {"number": number, "title": title,
             "body": f"old report\n\n<!-- nightly-state: {state} -->\n"}
            for number, title, state in issues
        ])

    def test_the_title_is_fixed(self):
        (step,) = [
            s for s in _nightly()["jobs"]["report"]["steps"] if s.get("name") == ISSUE_STEP
        ]
        assert step["env"]["TITLE"] == self.TITLE
        assert "${{" not in step["env"]["TITLE"]

    def test_the_first_run_opens_the_issue(self, tmp_path: Path):
        code, calls = _run_issue_step(tmp_path, "[]", "docker-image=success")
        assert code == 0
        assert [call.split()[:2] for call in calls] == [["issue", "list"], ["issue", "create"]]
        assert f"--title {self.TITLE}" in calls[1]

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


def test_the_mutation_run_skips_type_hint_changes_and_unchanged_modules():
    text = MUTATION.read_text(encoding="utf-8")
    assert "core/ReplaceBinaryOperator_BitOr_.*" in text
    (job,) = _load(MUTATION)["jobs"].values()
    (changed,) = [step for step in job["steps"] if step.get("id") == "changed"]
    assert "git log" in changed["run"] and "--since" in changed["run"]
    later = job["steps"][job["steps"].index(changed) + 1:]
    assert later
    assert [step.get("name") for step in later if "steps.changed.outputs.run" not in
            str(step.get("if", ""))] == []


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
    assert not any(step.get("continue-on-error") for job in workflow["jobs"].values()
                   for step in job["steps"])


def test_the_promotion_pull_request_asks_for_a_qa_note():
    workflow = _load(WORKFLOW_DIR / "promote.yml")
    steps = {step.get("name"): step.get("run", "") for step in workflow["jobs"]["open-pr"]["steps"]}
    body = steps["Build PR body from the commits being promoted"]
    assert "### QA note" in body
    for asked in ("Who tried it", "What they tried", "On which system"):
        assert asked in body
    # Running the workflow again must not wipe what a person wrote.
    update = steps["Open or update the promotion PR"]
    assert "gh pr view" in update and "### QA note" in update
    assert update.index("gh pr view") < update.index("gh pr edit")
