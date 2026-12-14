"""Keep the declared dependency floors in step with the minimum-version CI job.

``pyproject.toml`` is the one source of the floors, and the pinned file must
match it in both directions, so a new dependency cannot skip the job. See: #896
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from packaging.requirements import Requirement
from packaging.version import Version

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

REPO = Path(__file__).parents[1]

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

# The oldest release uv.lock may hold for packages that come in through other
# dependencies, for the same reason.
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

# These releases need Python 3.11 or newer, so the Python 3.10 part of the lock
# keeps the last release that still installs there.
NEEDS_PYTHON_311 = {"dnspython", "filelock", "pillow"}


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
        (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["minimum-dependencies"]
    commands = "\n".join(step.get("run", "") for step in job["steps"])

    assert "-r .github/requirements-minimum.txt" in commands
    assert "python -m pip check" in commands
    assert re.search(r"^pytest\b", commands, re.MULTILINE)


def test_minimum_job_covers_every_supported_python() -> None:
    workflow = yaml.safe_load(
        (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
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


def _only_for_python_310(package: dict) -> bool:
    markers = package.get("resolution-markers", [])
    return bool(markers) and all(
        marker.startswith("python_full_version < '3.11'") for marker in markers
    )


def test_lock_holds_no_release_older_than_allowed() -> None:
    packages = _locked_packages()
    assert set(LOCKED_OLDEST_ALLOWED) <= {package["name"] for package in packages}

    too_old = [
        f"{package['name']}=={package['version']}"
        for package in packages
        if package["name"] in LOCKED_OLDEST_ALLOWED
        and Version(package["version"]) < Version(LOCKED_OLDEST_ALLOWED[package["name"]])
        and not (package["name"] in NEEDS_PYTHON_311 and _only_for_python_310(package))
    ]
    assert not too_old, f"run `uv lock --upgrade-package NAME` for: {too_old}"
