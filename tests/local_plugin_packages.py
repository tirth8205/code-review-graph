"""Builds the desktop plugin's packages and web pages for tests, with a stand-in runtime.

These need no network and no compiler. The real build is
``scripts/build_local_plugin.py --out FOLDER`` on a Mac with Apple silicon.
"""

from __future__ import annotations

import html
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_local_plugin as build  # noqa: E402
from local_plugin import app as shared  # noqa: E402

App = shared.App
VERSION = "1.2.3"


def app(client: str) -> App:
    (found,) = [app for app in build.APPS if app.client == client]
    return found


def package(app: App, tmp_path: Path) -> Path:
    """The folder one AI app is given."""
    runtime = tmp_path / "runtime"
    if not runtime.exists():
        (runtime / "lib" / "python3.12" / "site-packages").mkdir(parents=True)
        python = tmp_path / build.PYTHON_COMMAND
        python.parent.mkdir()
        python.write_text("#!/bin/sh\n")
        python.chmod(0o755)
    folder = tmp_path / "folders" / app.client
    build.assemble(app, folder, runtime, VERSION, {"commit": "abc"})
    return folder


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def site(tmp_path: Path, *apps: App) -> Path:
    """The web pages for *apps*. Each download holds only the name of its app."""
    (tmp_path / "packages").mkdir()
    report = {}
    for app in apps:
        name = build.archive_name(app, VERSION)
        (tmp_path / "packages" / name).write_text(app.client)
        report[app.client] = {
            "archive": name, "sha256": app.client[0] * 64, "archive_bytes": 34_000_000,
        }
    build.website(tmp_path, VERSION, apps, report)
    return tmp_path / "site" / "plugin"


def steps(site: Path, section: str) -> str:
    """What the install page tells the user to paste."""
    page = (site / "index.html").read_text(encoding="utf-8")
    block = page.split(f'<section id="{section}">')[1].split("</section>")[0]
    return html.unescape(block.split("<pre><code>")[1].split("</code>")[0])


def programs(tmp_path: Path, **bodies: str) -> dict[str, str]:
    """An environment where these programs are stand-ins, with an empty home folder."""
    home, tools = tmp_path / "home", tmp_path / "tools"
    home.mkdir()
    tools.mkdir()
    for name, body in bodies.items():
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)
    return {"HOME": str(home), "PATH": f"{tools}:/usr/bin:/bin", "TMPDIR": str(tmp_path)}


def check_moved_in_whole(client: str, folder: str, tmp_path: Path) -> None:
    """An app that starts a plugin as soon as its folder appears must see all of it at once."""
    commands = ["sh", "-c", steps(site(tmp_path, app(client)), client)]
    target = tmp_path / "home" / folder / "code-review-graph"
    env = programs(
        tmp_path,
        curl='[ -z "$FAIL" ] && echo zip > plugin.zip',
        ditto=f'[ -f plugin.zip ] || exit 1\nls "{target}" > "{tmp_path}/while_unpacking"\n'
              'mkdir -p "$3" && touch "$3/launch.py"',
    )
    target.mkdir(parents=True)
    (target / "from_the_old_version").touch()

    subprocess.run(commands, env={**env, "FAIL": "1"}, cwd=tmp_path)
    assert [f.name for f in target.iterdir()] == ["from_the_old_version"]  # Still installed.

    subprocess.run(commands, env=env, cwd=tmp_path, check=True)
    assert (tmp_path / "while_unpacking").read_text().split() == ["from_the_old_version"]
    assert [f.name for f in target.iterdir()] == ["launch.py"]
