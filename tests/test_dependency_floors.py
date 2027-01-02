"""Keep the declared dependency floors in step with the minimum-version CI job.

``pyproject.toml`` is the one source of the floors, and the pinned file must
match it in both directions, so a new dependency cannot skip the job. See: #896
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.version import Version

REPO = Path(__file__).parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
SETUP_ACTION = REPO / ".github" / "actions" / "setup" / "action.yml"

# The oldest release of each direct dependency the server may run on. Older
# releases have bugs that were fixed upstream, so the declared floors, and the
# minimum-version job that installs them, must not drop below these.
OLDEST_ALLOWED = {
    "anyio": "4.14.2",
    "fastmcp": "3.4.10",
    "mcp": "1.30.0",
}

# Releases inside the declared ranges that have bugs fixed in a later release
# on the same line. `pip install -U code-review-graph` and `pipx upgrade` keep an
# installed dependency the range still allows, so the ranges have to leave these
# out rather than rely on the floor.
LEFT_OUT = {
    "fastmcp": ["4.0.0", "4.0.11", "4.1.0", "4.1.1"],
    "mcp": ["2.0.0", "2.0.1", "2.1.0", "2.1.1"],
}

# The first release on each line with those fixes; the ranges must keep them.
KEPT = {
    "fastmcp": ["3.4.10", "4.1.2"],
    "mcp": ["1.30.0", "2.2.0"],
}

# The oldest release of each grammar package we support. They come in through
# tree-sitter-language-pack, which sets no upper limit, so the minimum-version
# job pins them in .github/constraints-minimum.txt.
OLDEST_GRAMMARS = {
    "tree-sitter-c-sharp": "0.23.5",
    "tree-sitter-embedded-template": "0.25.0",
    "tree-sitter-yaml": "0.7.2",
}

# The oldest release uv.lock, or the minimum-version job, may hold for packages
# that come in through other dependencies, for the same reason.
LOCKED_OLDEST_ALLOWED = {
    "authlib": "1.9.1",
    "dnspython": "2.9.2",
    "filelock": "4.3.0",
    "joserfc": "1.7.6",
    "pillow": "13.0.0",
    "pyasn1": "0.6.5",
    "pyjwt": "2.15.0",
    "urllib3": "2.8.0",
}


def _project() -> dict:
    with (REPO / "pyproject.toml").open("rb") as source:
        return tomllib.load(source)["project"]


def _declared_floors() -> dict[str, str]:
    floors = {}
    for dependency in _project()["dependencies"]:
        requirement = dependency.split(";", 1)[0].strip()
        match = re.fullmatch(r"([A-Za-z0-9._-]+)>=([^,]+),<.+", requirement)
        assert match, f"{dependency!r} must declare a floor and an upper bound"
        floors[match[1]] = match[2]
    return floors


def _declared_requirements() -> dict[str, Requirement]:
    requirements = [Requirement(dependency) for dependency in _project()["dependencies"]]
    return {requirement.name: requirement for requirement in requirements}


def _pinned_floors() -> dict[str, str]:
    pins = {}
    text = (REPO / ".github" / "requirements-minimum.txt").read_text(encoding="utf-8")
    for line in text.splitlines():
        if line and not line.startswith("#"):
            package, version = line.split(";", 1)[0].strip().split("==", 1)
            pins[package] = version
    return pins


def test_every_declared_dependency_has_a_pinned_floor() -> None:
    assert _pinned_floors() == _declared_floors()


def test_minimum_job_checks_and_tests_the_floors() -> None:
    workflow = yaml.safe_load(
        (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["minimum-dependencies"]
    commands = "\n".join(step.get("run", "") for step in job["steps"])

    assert "-r .github/requirements-minimum.txt" in commands
    assert "python -m pip check" in commands
    assert re.search(r"^pytest\b", commands, re.MULTILINE)


def test_minimum_job_covers_every_supported_python() -> None:
    workflow = yaml.safe_load(
        (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    )
    supported = [
        classifier.rsplit(" ", 1)[1]
        for classifier in _project()["classifiers"]
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", classifier)
    ]

    job = workflow["jobs"]["minimum-dependencies"]
    assert job["strategy"]["matrix"]["python-version"] == supported


def test_declared_floors_are_not_older_than_allowed() -> None:
    floors = _declared_floors()
    too_old = {
        name: floors[name]
        for name, oldest in OLDEST_ALLOWED.items()
        if Version(floors[name]) < Version(oldest)
    }
    assert not too_old, f"raise these floors to {OLDEST_ALLOWED}: {too_old}"


def test_declared_ranges_leave_out_releases_with_later_fixes() -> None:
    requirements = _declared_requirements()
    allowed = [
        f"{name}=={version}"
        for name, versions in LEFT_OUT.items()
        for version in versions
        if requirements[name].specifier.contains(version)
    ]
    assert not allowed, f"exclude these from the ranges in pyproject.toml: {allowed}"


def test_declared_ranges_keep_the_fixed_releases() -> None:
    requirements = _declared_requirements()
    refused = [
        f"{name}=={version}"
        for name, versions in KEPT.items()
        for version in versions
        if not requirements[name].specifier.contains(version)
    ]
    assert not refused, f"the ranges in pyproject.toml must allow: {refused}"


def _locked_packages() -> list[dict]:
    with (REPO / "uv.lock").open("rb") as source:
        return tomllib.load(source)["package"]


def _minimum_constraints() -> dict[str, list[str]]:
    pins: dict[str, list[str]] = {}
    text = (REPO / ".github" / "constraints-minimum.txt").read_text(encoding="utf-8")
    for line in text.splitlines():
        if line and not line.lstrip().startswith("#"):
            name, version = line.split(";", 1)[0].strip().split("==", 1)
            pins.setdefault(name, []).append(version)
    return pins


def test_no_locked_release_is_older_than_allowed() -> None:
    held = [
        *((package["name"], package["version"]) for package in _locked_packages()),
        *((name, version) for name, pins in _minimum_constraints().items() for version in pins),
    ]
    assert set(LOCKED_OLDEST_ALLOWED) <= {name for name, _ in held}

    too_old = [
        f"{name}=={version}"
        for name, version in held
        if name in LOCKED_OLDEST_ALLOWED
        and Version(version) < Version(LOCKED_OLDEST_ALLOWED[name])
    ]
    assert not too_old, f"run `uv lock --upgrade-package NAME` for: {too_old}"


def test_minimum_job_holds_the_floors_and_the_oldest_grammars() -> None:
    constraints = _minimum_constraints()
    expected = {**_declared_floors(), **OLDEST_GRAMMARS}
    assert {name: constraints.get(name) for name in expected} == {
        name: [version] for name, version in expected.items()
    }


def _dev_extra() -> dict[str, Requirement]:
    found = map(Requirement, _project()["optional-dependencies"]["dev"])
    return {requirement.name: requirement for requirement in found}


def test_minimum_job_holds_every_development_tool() -> None:
    """A tool left out of the constraints would float, and could turn it red."""
    constraints = _minimum_constraints()
    wrong = [
        str(requirement)
        for name, requirement in _dev_extra().items()
        if not constraints.get(name)
        or not all(requirement.specifier.contains(version) for version in constraints[name])
    ]
    assert not wrong, f"run the command at the top of constraints-minimum.txt for: {wrong}"


def _pull_request_installs() -> list[tuple[str, str, dict[str, str]]]:
    """Every line of a pull request job that installs Python packages.

    Each comes with the job it is in and the variables its step sets.
    """
    found = []
    for path in (WORKFLOWS / "ci.yml", WORKFLOWS / "pr-review.yml", SETUP_ACTION):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        jobs = document.get("jobs") or {"action": document["runs"]}
        for name, job in jobs.items():
            for step in job["steps"]:
                for line in step.get("run", "").splitlines():
                    if re.search(r"\bpip install\b", line):
                        found.append((f"{path.name}: {name}", line, step.get("env", {})))
    return found


def test_every_pull_request_job_installs_locked_versions() -> None:
    """A new release of a dependency must not turn an open pull request red."""
    installs = _pull_request_installs()
    assert [where for where, *_ in installs] == [
        "ci.yml: release-checks",
        "ci.yml: minimum-dependencies",
        "action.yml: action",
    ]
    assert '-c "$PIP_CONSTRAINT"' in installs[0][1]
    assert "-c .github/constraints-minimum.txt" in installs[1][1]
    assert '-c "${PIP_CONSTRAINT}"' in installs[2][1]
    setup = SETUP_ACTION.read_text(encoding="utf-8")
    assert "uv export --frozen" in setup


def test_the_tool_that_builds_this_package_is_held_too() -> None:
    """pip fetches it apart from the rest, where ``-c`` does not reach.

    Older pip reads PIP_CONSTRAINT there and newer pip PIP_BUILD_CONSTRAINT.
    """
    with (REPO / "pyproject.toml").open("rb") as source:
        document = tomllib.load(source)
    needed = {Requirement(entry).name for entry in document["build-system"]["requires"]}
    group = document["dependency-groups"]["build-system"]
    assert {Requirement(entry).name for entry in group} == needed
    assert needed <= {package["name"] for package in _locked_packages()}
    assert needed <= set(_minimum_constraints())

    steps = [(where, env) for where, _, env in _pull_request_installs()]
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    packaging = [
        step["env"]
        for step in ci["jobs"]["release-checks"]["steps"]
        if "--check packaging" in step.get("run", "")
    ]
    assert len(packaging) == 1
    for where, env in [*steps, ("ci.yml: packaging", packaging[0])]:
        assert env.get("PIP_CONSTRAINT"), where
        assert env.get("PIP_BUILD_CONSTRAINT") == env["PIP_CONSTRAINT"], where


def test_every_package_a_pull_request_job_asks_for_is_in_the_lock() -> None:
    """The constraints say nothing about a package uv.lock does not hold."""
    locked = {package["name"] for package in _locked_packages()}
    asked = set()
    for name in ("ci.yml", "pr-review.yml"):
        workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
        for job in workflow["jobs"].values():
            for step in job["steps"]:
                if step.get("uses") == "./.github/actions/setup":
                    # The test job picks its extras with an expression.
                    words = re.sub(r"\$\{\{.*?\}\}", "", step["with"]["packages"]).split()
                    asked.update(word for word in words if word != "-e" and word[0] != ".")
    assert "bandit[toml]" in asked, "the scan found nothing"
    assert {Requirement(word).name for word in asked} <= locked


def test_lint_checks_that_the_lock_matches_pyproject() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    assert "uv lock --check" in [step.get("run") for step in workflow["jobs"]["lint"]["steps"]]


def test_a_plain_uv_run_has_what_the_test_options_need() -> None:
    """``uv run pytest`` installs the ``dev`` group, and CI the ``dev`` extra.

    pyproject.toml sets a time limit per test and the property tests import
    hypothesis, so both need the packages behind those. Neither may hold
    pytest-randomly, which shuffles every run where it is installed.
    """
    with (REPO / "pyproject.toml").open("rb") as source:
        group = {
            requirement.name: requirement
            for requirement in map(
                Requirement, tomllib.load(source)["dependency-groups"]["dev"]
            )
        }
    extra = _dev_extra()
    for name in ("hypothesis", "pytest-cov", "pytest-timeout"):
        assert group[name] == extra[name], name
    assert "pytest-randomly" not in {*group, *extra}
    assert "pytest-randomly" in {package["name"] for package in _locked_packages()}
