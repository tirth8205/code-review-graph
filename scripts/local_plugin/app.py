"""What every AI app's package has in common, and how one app describes its own.

Each file in ``apps/`` defines ``APPS``, and the build script finds it there. To add an
app: a file in ``apps/`` with its manifests, its section of the install page beside it,
its name in ``plugin_server.CLIENTS``, and a test.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

NAME = "code-review-graph"
TITLE = "Code Review Graph"
SITE = "https://code-review-graph.com"
REPOSITORY = "https://github.com/tirth8205/code-review-graph"
AUTHOR = "Tirth"
SUMMARY = "Find definitions, callers, tests and change impact in a repository on your Mac."
PROMPTS = [
    "Where is this function defined, and what calls it?",
    "Which tests cover the code I changed?",
    "What could my uncommitted changes break?",
]
#: Where every package keeps its own Python, and its copy of the logo.
PYTHON_COMMAND = "runtime/bin/python3.12"
LOGO = "assets/icon.png"

#: Paths and what to write there as JSON.
Files = dict[str, dict]


@dataclass(frozen=True)
class App:
    """One AI app: what its package says, and how the website offers it."""

    client: str
    name: str
    company: str
    #: The files that tell the app what the package is and how to start it, for a version.
    manifests: Callable[[str], Files]
    #: The app's section of the install page. It may use @FILE@, @SIZE@ and @SUM@.
    section: Path
    suffix: str = "zip"
    #: Whether the app's format has room for a skill.
    skill: bool = True
    #: More files for the website, from the version, the download's address and its SHA-256.
    listings: Callable[[str, str, str], Files] = lambda version, url, sha256: {}


def about(version: str) -> dict:
    """The fields that every app's manifest shares."""
    return {
        "name": NAME, "version": version, "description": SUMMARY, "author": {"name": AUTHOR},
        "homepage": SITE, "repository": REPOSITORY, "license": "MIT",
        "keywords": ["code-review", "call-graph", "tests", "impact-analysis"],
    }


def server(client: str, root: str, command: str) -> dict:
    """How to start the server. *root* is what the app replaces with the plugin's folder."""
    return {"command": command, "args": ["-I", "-B", f"{root}/launch.py", "--client", client]}


def load_apps() -> tuple[App, ...]:
    """Every app in ``apps/``, by name."""
    found: list[App] = []
    for path in (Path(__file__).parent / "apps").glob("*.py"):
        found += importlib.import_module(f"local_plugin.apps.{path.stem}").APPS
    return tuple(sorted(found, key=lambda app: app.name))
