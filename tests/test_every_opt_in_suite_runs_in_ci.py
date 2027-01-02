"""Every suite the ordinary run leaves out has a job that runs it on pull requests.

Tests with a marker such as ``cli_surface`` skip unless the run asks for them
by name. For a long time no workflow asked for most of them: some 860 tests
ran nowhere, and one had been red for weeks with nobody to see it. The
promotion gate alone is too late: it runs once a change is on ``testing``.
"""

from __future__ import annotations

import shlex
import tomllib
from pathlib import Path
from typing import Callable, Iterator

import pytest
import yaml
from _pytest.mark.expression import Expression

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _markers() -> list[str]:
    with (ROOT / "pyproject.toml").open("rb") as source:
        options = tomllib.load(source)["tool"]["pytest"]["ini_options"]
    return [entry.split(":", 1)[0] for entry in options["markers"]]


# Suites that only the promotion gate runs, each with its reason.
ONLY_AT_PROMOTION = {
    "corpus": "clones eight outside repositories, so it can fail for outside reasons",
}

# A step with this runs even after an earlier one failed. Any other condition
# could keep a suite from running, so a job or step that has one does not count.
RUNS_ANYWAY = {None, "${{ !cancelled() }}"}


def _runs_on_every_pull_request(workflow: dict) -> bool:
    """Whether each pull request into ``staging`` starts *workflow*."""
    # YAML reads the key "on" as true.
    triggers = workflow.get("on", workflow.get(True))
    if "pull_request" not in triggers:
        return False
    # A filter on files or on the kind of event would leave some of them out.
    filters = triggers["pull_request"] or {}
    return set(filters) <= {"branches"} and "staging" in filters.get("branches", ["staging"])


def _runs_at_promotion(workflow: dict) -> bool:
    """Whether each merge to ``testing`` starts *workflow*."""
    push = workflow.get("on", workflow.get(True)).get("push") or {}
    return "testing" in push.get("branches", [])


def _commands(folder: Path, starts: Callable[[dict], bool]) -> Iterator[tuple[str, str]]:
    """Yield each shell command that runs pytest, with the job it is in.

    Only the workflows that *starts* says yes to count.
    """
    for path in sorted(folder.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not starts(workflow):
            continue
        for name, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                if not {job.get("if"), step.get("if")} <= RUNS_ANYWAY:
                    continue
                for line in step.get("run", "").splitlines():
                    if "pytest" in line or "promotion_gate.py run" in line:
                        yield f"{path.name}: {name}", line


def _marker_expressions(command: str) -> list[str]:
    words = shlex.split(command)
    return [
        value
        for option, value in zip(words, words[1:])
        if option == "-m" and value != "pytest"
    ]


def _asks_for(expression: str, marker: str) -> bool:
    """Whether *expression* names *marker*, and does not merely let it through.

    ``not browser`` also matches a test marked ``surface``, but such a test
    skips itself, because the run never asked for it by name.
    """
    compiled = Expression.compile(expression)
    return compiled.evaluate(lambda name, **_: name == marker) and not compiled.evaluate(
        lambda name, **_: False
    )


def _jobs_that_ask_for(
    marker: str,
    folder: Path = WORKFLOWS,
    starts: Callable[[dict], bool] = _runs_on_every_pull_request,
) -> list[str]:
    return [
        job
        for job, command in _commands(folder, starts)
        for expression in _marker_expressions(command)
        if _asks_for(expression, marker)
    ]


@pytest.mark.parametrize("marker", sorted(set(_markers()) - set(ONLY_AT_PROMOTION)))
def test_a_pull_request_runs_the_suite(marker: str) -> None:
    assert _jobs_that_ask_for(marker), (
        f"no job runs the tests marked {marker!r} on a pull request, so nobody sees them break; "
        "add the marker to the opt-in-suites job in ci.yml"
    )


@pytest.mark.parametrize("marker", ONLY_AT_PROMOTION)
def test_the_promotion_gate_runs_a_suite_left_to_it(marker: str) -> None:
    assert marker in _markers()
    assert _jobs_that_ask_for(marker, starts=_runs_at_promotion)


def test_each_marker_is_listed_once() -> None:
    markers = _markers()
    assert sorted(set(markers)) == sorted(markers)


JOB = "    runs-on: x\n    steps:\n      - run: pytest -m {}\n"


@pytest.mark.parametrize(
    ("trigger", "counts"),
    [
        ("pull_request:", True),
        ("pull_request:\n    branches: [main, staging]", True),
        ("pull_request:\n    branches: [main, testing]", False),
        ("pull_request:\n    paths: [docs/**]", False),
        ("push:\n    branches: [testing]\n  workflow_dispatch:", False),
        ("workflow_dispatch:", False),
    ],
)
def test_only_a_workflow_that_every_pull_request_starts_counts(
    tmp_path: Path, trigger: str, counts: bool
) -> None:
    (tmp_path / "suites.yml").write_text(
        f"on:\n  {trigger}\njobs:\n  a:\n" + JOB.format("corpus"), encoding="utf-8"
    )
    assert _jobs_that_ask_for("corpus", tmp_path) == (["suites.yml: a"] if counts else [])


def test_a_job_or_step_with_a_condition_does_not_count(tmp_path: Path) -> None:
    """Nor does a run that only lets the marker through."""
    (tmp_path / "gated.yml").write_text(
        "on:\n  pull_request:\n  workflow_dispatch:\njobs:\n"
        "  b:\n    if: github.event_name == 'workflow_dispatch'\n" + JOB.format("upgrade")
        + "  c:\n" + JOB.format('"not browser"')
        + "  d:\n" + JOB.format('"exports or surface"')
        + "  e:\n" + JOB.format("concurrency")
        + "        if: github.event_name == 'push'\n"
        + "  f:\n" + JOB.format("determinism")
        + "        if: ${{ !cancelled() }}\n",
        encoding="utf-8",
    )
    found = {name: _jobs_that_ask_for(name, tmp_path) for name in (
        "upgrade", "browser", "concurrency", "exports", "surface", "determinism",
    )}
    assert found == {
        "upgrade": [], "browser": [], "concurrency": [],
        "exports": ["gated.yml: d"], "surface": ["gated.yml: d"],
        "determinism": ["gated.yml: f"],
    }


def test_one_python_runs_the_suite_with_every_optional_extra() -> None:
    """The jedi and igraph tests skip where those are missing, so one leg has both."""
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    steps = ci["jobs"]["test"]["steps"]
    install = next(step["with"] for step in steps if step.get("uses") == "./.github/actions/setup")
    assert "matrix.python-version == '3.13' && ',enrichment,communities'" in install["packages"]
    switch = next(step for step in steps if "CRG_REQUIRE_EXTRAS=1" in step.get("run", ""))
    assert switch["if"] == "matrix.python-version == '3.13'"
    assert steps.index(switch) < next(
        index for index, step in enumerate(steps) if "pytest" in step.get("run", "")
    )
