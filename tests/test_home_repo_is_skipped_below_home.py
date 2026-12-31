"""A home folder kept in Git is not the repository of every folder below it.

Issue #1255, PR #1264: with a dotfiles repository in ``$HOME/.git``, a build in
a plain folder below home built a graph of all of home. The CLI now passes over
that repository from below home. These tests pin the same for the hooks, and
that a build there still lists every file in the folder.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from code_review_graph import hook_update, skills, uninstall
from code_review_graph.incremental import collect_all_files

_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "CRG Test",
    "GIT_AUTHOR_EMAIL": "crg-tests@example.invalid",
    "GIT_COMMITTER_NAME": "CRG Test",
    "GIT_COMMITTER_EMAIL": "crg-tests@example.invalid",
}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_IDENTITY},
    )


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A home folder that is a Git repository, with a plain folder below it."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
    _git(home, "init", "-q")
    (home / "testing").mkdir()
    (home / "testing" / "app.py").write_text("def a():\n    pass\n", encoding="utf-8")
    return home.resolve()


def _give_graph(repo: Path) -> None:
    data = repo / ".code-review-graph"
    data.mkdir(exist_ok=True)
    (data / "graph.db").write_bytes(b"")


def _edit(cwd: Path, file_path: Path) -> dict:
    return {"cwd": str(cwd), "tool_name": "Edit", "tool_input": {"file_path": str(file_path)}}


def _targets(monkeypatch, payload: dict, existing_only: bool = False) -> list[Path]:
    calls: list[Path] = []
    monkeypatch.setattr(
        hook_update, "_update_repo", lambda root, *_edited: calls.append(root)
    )
    monkeypatch.setattr(hook_update.sys, "stdin", io.StringIO(json.dumps(payload)))
    hook_update.run_update_hook(existing_only=existing_only)
    return calls


def test_edit_below_home_does_not_update_the_home_repo(monkeypatch, home):
    testing = home / "testing"

    assert _targets(monkeypatch, _edit(testing, testing / "app.py")) == []


def test_edit_below_home_leaves_an_existing_home_graph_alone(monkeypatch, home):
    _give_graph(home)
    testing = home / "testing"

    assert _targets(monkeypatch, _edit(testing, testing / "app.py")) == []
    assert _targets(monkeypatch, _edit(testing, testing / "app.py"), existing_only=True) == []


def test_session_started_in_home_still_updates_home(monkeypatch, home):
    testing = home / "testing"

    assert _targets(monkeypatch, _edit(home, testing / "app.py")) == [home]
    assert _targets(monkeypatch, _edit(home, home / ".bashrc")) == [home]


def test_nested_repo_below_home_is_still_found(monkeypatch, home):
    repo = home / "work" / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "mod.py").write_text("x = 1\n", encoding="utf-8")

    assert _targets(monkeypatch, _edit(repo, repo / "mod.py")) == [repo.resolve()]


def test_a_submodule_below_home_does_not_hand_its_edit_to_home(monkeypatch, home):
    _give_graph(home)
    sub = (home / "testing").resolve()
    monkeypatch.setattr(hook_update, "_toplevel", lambda _start, allow=None: sub)
    monkeypatch.setattr(hook_update, "_superproject", lambda repo: home if repo == sub else None)

    assert hook_update._repo_for_file(sub / "app.py", None) is None
    assert hook_update._repo_for_file(sub / "app.py", home) == home


def test_status_hooks_below_home_report_nothing(monkeypatch, home):
    _give_graph(home)
    payload = {"cwd": str(home / "testing")}
    monkeypatch.setattr(hook_update.sys, "stdin", io.StringIO(json.dumps(payload)))

    assert hook_update._hook_repo() is None


def test_status_hook_in_home_reports_home(monkeypatch, home):
    monkeypatch.setattr(hook_update.sys, "stdin", io.StringIO(json.dumps({"cwd": str(home)})))

    assert hook_update._hook_repo() == home


@pytest.mark.skipif(sys.platform == "win32", reason="runs the POSIX hook commands")
@pytest.mark.parametrize("which", ["shipped", "path-copy", "pinned"])
def test_session_hook_below_home_does_not_name_the_home_repo(tmp_path, monkeypatch, home, which):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("git", "cat"):
        found = shutil.which(tool)
        assert found is not None
        (bin_dir / tool).symlink_to(found)
    log = tmp_path / "cli.log"
    fake = bin_dir / "code-review-graph"
    fake.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\n', encoding="utf-8")
    fake.chmod(0o755)
    program = skills._HookProgram(
        f"[ -x {skills._sh_single_quote(str(fake))} ]", skills._sh_single_quote(str(fake))
    )
    monkeypatch.setattr(skills, "_hook_program", lambda: program)
    hooks_json = Path(__file__).resolve().parent.parent / "hooks" / "hooks.json"
    commands = {
        "shipped": json.loads(hooks_json.read_text(encoding="utf-8")),
        "path-copy": skills.generate_hooks_config(Path("."), program=skills._PATH_HOOK_PROGRAM),
        "pinned": skills.generate_hooks_config(Path(".")),
    }
    command = commands[which]["hooks"]["SessionStart"][0]["hooks"][0]["command"]

    proc = subprocess.run(
        ["/bin/sh", "-c", command],
        input="{}",
        capture_output=True,
        text=True,
        cwd=home / "testing",
        env={"PATH": str(bin_dir), "HOME": str(home)},
        timeout=30,
    )

    assert proc.returncode == 0, proc.stderr
    # ``status`` finds the folder itself, so the home repository is never named.
    assert log.read_text(encoding="utf-8").split() == ["status"]


def test_the_2_4_0_1_session_hook_is_still_ours(tmp_path, monkeypatch):
    """Install replaces, and uninstall removes, the session hook 2.4.0.1 wrote."""
    old = skills._claude_session_hook_command(
        skills._hook_program(), skills._v2401_session_status_body
    )
    path_old = skills._claude_session_hook_command(
        skills._PATH_HOOK_PROGRAM, skills._v2401_session_status_body
    )
    assert old != skills._claude_session_hook_command(skills._hook_program())
    assert skills._is_generated_hook_command(old)

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir()
    for command in (old, path_old):
        hook = {"matcher": "", "hooks": [{"type": "command", "command": command}]}
        settings.write_text(
            json.dumps({"model": "kept", "hooks": {"SessionStart": [hook]}}), encoding="utf-8"
        )
        uninstall.run(repo=repo, keep_data=True)
        assert json.loads(settings.read_text(encoding="utf-8")) == {"model": "kept"}, command


def test_build_below_home_lists_files_the_home_repo_does_not_track(home):
    testing = home / "testing"
    (testing / "untracked.py").write_text("def b():\n    pass\n", encoding="utf-8")
    _git(home, "add", "testing/app.py")
    _git(home, "commit", "-q", "-m", "dotfiles")

    found = {Path(path).name for path in collect_all_files(testing)}

    assert {"app.py", "untracked.py"} <= found
