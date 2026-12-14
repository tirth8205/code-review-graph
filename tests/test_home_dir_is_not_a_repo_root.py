"""The home folder is not a project root a tool call can pick.

crg makes ``~/.code-review-graph`` itself, to hold the registry, and that is
also the folder ``_validate_repo_root`` took as the sign of a project. So
once crg had run, the home folder passed as a ``repo_root``, and
``get_review_context`` with ``changed_files=[".ssh/id_rsa"]`` sent that
file's text back as a source snippet.

Now a root a tool call names may not be the home folder, a folder above it,
crg's own state folder, or a folder whose only marker is that state folder.
A root the person running crg named themselves still works: ``serve --repo``,
``CRG_REPO_ROOT``, and the CLI's ``--repo`` or working folder.

Review snippets are also read only for files the graph holds or Git tracks,
and never for a file Git ignores, so a root that does pass cannot be used to
read a stray file inside it either.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_review_graph import cli
from code_review_graph import main as crg_main
from code_review_graph.registry import Registry
from code_review_graph.tools import _validate_repo_root, build_or_update_graph
from code_review_graph.tools.review import get_review_context

KEY_TEXT = "FAKE-KEY-TEXT-THAT-MUST-NEVER-BE-RETURNED"
SECRET_TEXT = "FAKE-ENV-VALUE-THAT-MUST-NEVER-BE-RETURNED"
UNTRACKED_TEXT = "UNTRACKED-NOTE-THAT-MUST-NEVER-BE-RETURNED"
STALE_TEXT = "IGNORED-GRAPH-FILE-THAT-MUST-NEVER-BE-RETURNED"


@pytest.fixture
def home(monkeypatch) -> Path:
    """The test home, with crg's state folder in its default place."""
    monkeypatch.delenv("CRG_HOME", raising=False)
    monkeypatch.delenv("CRG_REPO_ROOT", raising=False)
    monkeypatch.setattr(crg_main, "_default_repo_root", None)
    monkeypatch.setattr(crg_main, "_multi_repo", False)
    home = Path.home()
    ssh = home / ".ssh"
    ssh.mkdir()
    (ssh / "id_rsa").write_text(KEY_TEXT + "\n", encoding="utf-8")
    # The registry is what makes ~/.code-review-graph on a real machine.
    Registry()
    assert (home / ".code-review-graph").is_dir()
    return home


def _outcome(call) -> str:
    """Run *call* and return everything it gave back, an error included."""
    try:
        return json.dumps(call(), default=str)
    except Exception as exc:  # noqa: BLE001 - the error text is the result
        return f"error: {type(exc).__name__}: {exc}"


# -- roots a tool call may not use -------------------------------------------


def test_home_with_crg_state_folder_is_refused(home):
    with pytest.raises(ValueError, match="home folder"):
        _validate_repo_root(home)


def test_review_context_does_not_return_a_file_from_home(home):
    outcome = _outcome(lambda: get_review_context(
        changed_files=[".ssh/id_rsa"], repo_root=str(home),
    ))
    assert outcome.startswith("error:"), outcome
    assert KEY_TEXT not in outcome


def test_mcp_review_tool_does_not_return_a_file_from_home(home):
    outcome = _outcome(lambda: asyncio.run(crg_main.get_review_context_tool(
        changed_files=[".ssh/id_rsa"], repo_root=str(home),
    )))
    assert outcome.startswith("error:"), outcome
    assert "repo_root" in outcome and "project root" in outcome
    assert KEY_TEXT not in outcome


def test_home_that_is_a_git_repository_is_refused(home):
    (home / ".git").mkdir()
    with pytest.raises(ValueError, match="home folder"):
        _validate_repo_root(home)


def test_folders_above_home_are_refused(tmp_path, monkeypatch):
    outer = tmp_path / "outer"
    home = outer / "home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    (outer / ".git").mkdir()
    with pytest.raises(ValueError, match="home folder"):
        _validate_repo_root(outer)
    with pytest.raises(ValueError, match="home folder"):
        _validate_repo_root(Path(home.anchor))


def test_parent_of_a_custom_state_folder_is_refused(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setenv("CRG_HOME", str(state / ".code-review-graph"))
    Registry()
    assert (state / ".code-review-graph").is_dir()
    with pytest.raises(ValueError, match="state folder"):
        _validate_repo_root(state)


def test_the_state_folder_itself_is_refused(home):
    state = home / ".code-review-graph"
    (state / ".git").mkdir()
    with pytest.raises(ValueError, match="state folder"):
        _validate_repo_root(state)


def test_home_matching_ignores_letter_case(home, monkeypatch):
    """Windows paths ignore case; the check must too."""
    monkeypatch.setattr(os.path, "normcase", lambda path: str(path).lower())
    with pytest.raises(ValueError, match="home folder"):
        _validate_repo_root(Path(str(home).upper()))


# -- roots that still work ----------------------------------------------------


def test_project_with_only_a_marker_folder_is_accepted(home, tmp_path):
    project = tmp_path / "project"
    (project / ".code-review-graph").mkdir(parents=True)
    assert _validate_repo_root(project) == project.resolve()


def test_crg_repo_root_naming_home_keeps_it_usable(home, monkeypatch):
    monkeypatch.setenv("CRG_REPO_ROOT", str(home))
    assert _validate_repo_root(home) == home.resolve()


def test_serve_repo_naming_home_keeps_it_usable(home, monkeypatch):
    seen: list[str] = []

    def fake_run(**_kwargs):
        default = asyncio.run(crg_main.list_graph_stats_tool())
        named = asyncio.run(crg_main.list_graph_stats_tool(repo_root=str(home)))
        seen.extend([default["status"], named["status"]])

    monkeypatch.setattr(crg_main.mcp, "run", fake_run)
    crg_main.main(repo_root=str(home))
    assert seen == ["ok", "ok"]
    # The trust ends with the server.
    with pytest.raises(ValueError, match="home folder"):
        _validate_repo_root(home)


def test_server_started_in_home_without_repo_does_not_serve_it(home, monkeypatch):
    """A root the server only fell back to is not one the user named."""
    monkeypatch.chdir(home)
    outcomes: list[str] = []

    def fake_run(**_kwargs):
        outcomes.append(_outcome(lambda: asyncio.run(crg_main.get_review_context_tool(
            changed_files=[".ssh/id_rsa"],
        ))))

    monkeypatch.setattr(crg_main.mcp, "run", fake_run)
    crg_main.main(repo_root=None)
    assert len(outcomes) == 1
    assert outcomes[0].startswith("error:"), outcomes[0]
    assert KEY_TEXT not in outcomes[0]


def test_cli_build_with_repo_home_still_works(home, monkeypatch, capsys):
    (home / "tool.py").write_text("def tool():\n    return 1\n", encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv", ["code-review-graph", "build", "--repo", str(home), "--quiet"],
    )
    cli.main()
    assert "Error" not in capsys.readouterr().err
    # The trust ends with the command.
    with pytest.raises(ValueError, match="home folder"):
        _validate_repo_root(home)


# -- what a review reads inside a root that passes ----------------------------


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_review_reads_only_graph_or_tracked_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "app.py").write_text("def app():\n    return 1\n", encoding="utf-8")
    (repo / "stale.py").write_text(f"# {STALE_TEXT}\n", encoding="utf-8")
    (repo / "notes.txt").write_text("tracked notes\n", encoding="utf-8")
    _git(repo, "add", "app.py", "stale.py", "notes.txt")
    _git(repo, "commit", "-q", "-m", "init")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(repo), postprocess="none")
    assert result["status"] == "ok", result

    # stale.py stays in the graph but Git now ignores it.
    _git(repo, "rm", "-q", "--cached", "stale.py")
    (repo / ".gitignore").write_text(".env\nstale.py\n", encoding="utf-8")
    (repo / ".env").write_text(f"TOKEN={SECRET_TEXT}\n", encoding="utf-8")
    (repo / "later.txt").write_text(UNTRACKED_TEXT + "\n", encoding="utf-8")

    result = get_review_context(
        changed_files=["app.py", "notes.txt", ".env", "later.txt", "stale.py"],
        repo_root=str(repo),
        base="HEAD",
    )
    assert result["status"] == "ok", result
    snippets = result["context"]["source_snippets"]
    assert "def app" in snippets["app.py"]
    assert "tracked notes" in snippets["notes.txt"]
    text = json.dumps(result)
    assert SECRET_TEXT not in text
    assert UNTRACKED_TEXT not in text
    assert STALE_TEXT not in text


def test_review_without_git_reads_only_graph_files(tmp_path):
    project = tmp_path / "plain"
    (project / ".code-review-graph").mkdir(parents=True)
    (project / "app.py").write_text("def app():\n    return 1\n", encoding="utf-8")
    result = build_or_update_graph(
        full_rebuild=True, repo_root=str(project), postprocess="none",
    )
    assert result["status"] == "ok", result
    (project / "notes.txt").write_text(UNTRACKED_TEXT + "\n", encoding="utf-8")

    result = get_review_context(
        changed_files=["app.py", "notes.txt"], repo_root=str(project),
    )
    assert result["status"] == "ok", result
    snippets = result["context"]["source_snippets"]
    assert "def app" in snippets["app.py"]
    assert UNTRACKED_TEXT not in json.dumps(result)


def test_token_estimate_skips_files_outside_the_root(tmp_path):
    from code_review_graph.context_savings import estimate_file_tokens

    project = tmp_path / "project"
    project.mkdir()
    (project / "inside.py").write_text("x" * 40, encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("y" * 4000, encoding="utf-8")
    assert estimate_file_tokens(project, ["inside.py"]) == 10
    assert estimate_file_tokens(project, ["inside.py", "../outside.txt"]) == 10
    assert estimate_file_tokens(project, ["inside.py", str(outside)]) == 10
