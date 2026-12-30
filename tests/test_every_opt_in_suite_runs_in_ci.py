"""Every suite the ordinary run leaves out has a CI job that runs it.

Tests with a marker such as ``cli_surface`` skip unless the run asks for them
by name. For a long time no workflow asked for most of them: some 860 tests
ran nowhere, and one had been red for weeks with nobody to see it.
"""

from __future__ import annotations

import shlex
import tomllib
from pathlib import Path
from typing import Iterator

import pytest
import yaml
from _pytest.mark.expression import Expression

ROOT = Path(__file__).parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _markers() -> list[str]:
    with (ROOT / "pyproject.toml").open("rb") as source:
        options = tomllib.load(source)["tool"]["pytest"]["ini_options"]
    return [entry.split(":", 1)[0] for entry in options["markers"]]


def _runs_by_itself(workflow: dict) -> bool:
    """Whether anything but a person pressing a button starts *workflow*."""
    # YAML reads the key "on" as true.
    return set(workflow.get("on", workflow.get(True))) != {"workflow_dispatch"}


def _commands(folder: Path) -> Iterator[tuple[str, str]]:
    """Yield each shell command that runs pytest, with the job it is in."""
    for path in sorted(folder.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not _runs_by_itself(workflow):
            continue
        for name, job in workflow["jobs"].items():
            for step in job.get("steps", []):
                if "workflow_dispatch" in f"{job.get('if')} {step.get('if')}":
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


def _jobs_that_ask_for(marker: str, folder: Path = WORKFLOWS) -> list[str]:
    return [
        job
        for job, command in _commands(folder)
        for expression in _marker_expressions(command)
        if _asks_for(expression, marker)
    ]


@pytest.mark.parametrize("marker", _markers())
def test_a_workflow_runs_the_suite(marker: str) -> None:
    assert _jobs_that_ask_for(marker), (
        f"no workflow runs the tests marked {marker!r}, so they are skipped everywhere; "
        "add the marker to the opt-in-suites job in ci.yml"
    )


def test_each_marker_is_listed_once() -> None:
    markers = _markers()
    assert sorted(set(markers)) == sorted(markers)


def test_a_suite_that_only_a_person_can_start_does_not_count(tmp_path: Path) -> None:
    """The four ways a suite can look covered and not be."""
    job = "    runs-on: x\n    steps:\n      - run: pytest -m {}\n"
    (tmp_path / "manual.yml").write_text(
        "on:\n  workflow_dispatch:\njobs:\n  a:\n" + job.format("corpus"), encoding="utf-8"
    )
    (tmp_path / "gated.yml").write_text(
        "on:\n  pull_request:\n  workflow_dispatch:\njobs:\n"
        "  b:\n    if: github.event_name == 'workflow_dispatch'\n" + job.format("upgrade")
        + "  c:\n" + job.format('"not browser"')
        + "  d:\n" + job.format('"exports or surface"')
        + "  e:\n" + job.format("concurrency")
        + "        if: github.event_name == 'workflow_dispatch'\n",
        encoding="utf-8",
    )
    found = {name: _jobs_that_ask_for(name, tmp_path) for name in (
        "corpus", "upgrade", "e2e", "browser", "concurrency", "exports", "surface",
    )}
    assert found == {
        "corpus": [], "upgrade": [], "e2e": [], "browser": [], "concurrency": [],
        "exports": ["gated.yml: d"], "surface": ["gated.yml: d"],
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
