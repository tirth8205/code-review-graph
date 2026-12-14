"""Git, as code-review-graph runs it, never starts a program a repository names.

code-review-graph runs git in folders that an MCP client or an edit hook
names. Some git config keys name a program for git to start:
``core.fsmonitor``, ``diff.external``, ``diff.<driver>.textconv``,
``gpg.program`` (with ``log.showSignature``) and the hooks under
``core.hooksPath``. Every git command now goes through
:mod:`code_review_graph.git_runner`, which turns all of these off, and a folder
that git reads as a bare repository (one committed inside a checkout, say) is
refused as ``repo_root``.

Each fixture first runs plain git to show the program does start there, so a
git that would never start it skips the test instead of passing it.
"""

from __future__ import annotations

import ast
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from code_review_graph import changes, hook_update
from code_review_graph.incremental import get_all_tracked_files
from code_review_graph.tools._common import _validate_repo_root
from code_review_graph.tools.build import build_or_update_graph
from code_review_graph.tools.query import query_graph
from code_review_graph.tools.review import detect_changes_func, get_review_context

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

PACKAGE = Path(__file__).resolve().parents[1] / "code_review_graph"
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="needs an executable sh script")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, stdin=subprocess.DEVNULL
    )


def _program(tmp_path: Path, name: str) -> tuple[str, Path]:
    """A config value that starts Python to write a marker file, and that file.

    Git starts these values through its shell, on Windows too, so the paths
    are quoted and use forward slashes.
    """
    marker = tmp_path / f"{name}.ran"
    script = tmp_path / f"{name}.py"
    script.write_text(
        "import pathlib, sys\npathlib.Path(sys.argv[1]).write_text('ran')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    command = " ".join(
        f'"{Path(part).as_posix()}"' for part in (sys.executable, script, marker)
    )
    return command, marker


def _sh_program(tmp_path: Path, path: Path, name: str) -> Path:
    """An executable sh script at ``path`` that writes a marker file."""
    marker = tmp_path / f"{name}.ran"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho ran > '{marker}'\nexit 1\n", encoding="utf-8")
    path.chmod(0o755)
    return marker


def _plain_git_starts(repo: Path, marker: Path, *args: str) -> bool:
    """Run plain git once; True when it started the program. Clears the marker."""
    subprocess.run(["git", *args], cwd=repo, capture_output=True, stdin=subprocess.DEVNULL)
    ran = marker.exists()
    if ran:
        marker.unlink()
    return ran


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A checkout with two commits and an uncommitted edit to ``app.py``."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    app = root / "app.py"
    app.write_text("def greet(name):\n    return name\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-q", "-m", "first")
    app.write_text(
        "def greet(name):\n    return name.title()\n\n\ndef main():\n    return greet('x')\n",
        encoding="utf-8",
    )
    _git(root, "commit", "-q", "-am", "second")
    app.write_text(
        "def greet(name):\n    return name.upper()\n\n\ndef main():\n    return greet('x')\n",
        encoding="utf-8",
    )
    return root


def _build(repo: Path) -> None:
    result = build_or_update_graph(full_rebuild=True, repo_root=str(repo), postprocess="none")
    assert result["status"] == "ok", result


def _hook_payload(repo: Path, edited: Path) -> dict:
    return {"cwd": str(repo), "tool_input": {"file_path": str(edited)}}


def _config_quote(value: str) -> str:
    """``value`` as a quoted git config value, so its own quotes survive."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _refused(call) -> bool:
    """True when a tool refused its ``repo_root``, by raising or by answering error."""
    try:
        result = call()
    except ValueError:
        return True
    return result.get("status") == "error"


def _runner():
    from code_review_graph import git_runner

    return git_runner


# ---------------------------------------------------------------------------
# A .git/config that names programs
# ---------------------------------------------------------------------------


def test_fsmonitor_in_repo_config_never_starts(repo, tmp_path, monkeypatch):
    command, marker = _program(tmp_path, "fsmonitor")
    _git(repo, "config", "core.fsmonitor", command)
    if not _plain_git_starts(repo, marker, "ls-files", "--others", "--exclude-standard"):
        pytest.skip("this git does not start core.fsmonitor for ls-files")

    _build(repo)
    assert not marker.exists(), "build started core.fsmonitor"

    # Written after the build, so the graph has never seen it.
    (repo / "extra.py").write_text("def extra():\n    return 1\n", encoding="utf-8")
    answer = query_graph("callers_of", "no_such_function", repo_root=str(repo))
    assert not marker.exists(), "query_graph started core.fsmonitor"
    assert "1 source file(s) untracked by git" in json.dumps(answer), answer

    review = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    assert not marker.exists(), "detect_changes started core.fsmonitor"
    assert review["status"] == "ok", review
    assert any(
        row.get("name") == "greet" for row in review.get("changed_functions", [])
    ), review

    context = get_review_context(base="HEAD~1", repo_root=str(repo))
    assert not marker.exists(), "get_review_context started core.fsmonitor"
    assert context["status"] == "ok", context

    update = build_or_update_graph(repo_root=str(repo), postprocess="none")
    assert not marker.exists(), "update started core.fsmonitor"
    assert update["status"] == "ok", update

    payload = json.dumps(_hook_payload(repo, repo / "app.py"))
    monkeypatch.setattr(hook_update.sys, "stdin", io.StringIO(payload))
    hook_update.run_update_hook()
    assert not marker.exists(), "the edit hook started core.fsmonitor"


def test_external_diff_and_textconv_never_start(repo, tmp_path):
    external, external_marker = _program(tmp_path, "external")
    textconv, textconv_marker = _program(tmp_path, "textconv")
    _git(repo, "config", "diff.external", external)
    _git(repo, "config", "diff.crg.textconv", textconv)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("*.py diff=crg\n", encoding="utf-8")
    if not _plain_git_starts(repo, external_marker, "diff", "HEAD~1", "--"):
        pytest.skip("this git does not start diff.external")
    if not _plain_git_starts(repo, textconv_marker, "diff", "--no-ext-diff", "HEAD~1", "--"):
        pytest.skip("this git does not start diff.<driver>.textconv")

    _build(repo)
    review = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    context = get_review_context(base="HEAD~1", repo_root=str(repo))

    assert not external_marker.exists(), "a review started diff.external"
    assert not textconv_marker.exists(), "a review started diff.<driver>.textconv"
    assert review["status"] == "ok" and context["status"] == "ok"
    assert changes.parse_git_diff_ranges(str(repo), "HEAD~1"), "lost the changed lines"


@POSIX_ONLY
def test_signature_check_never_starts_gpg_program(repo, tmp_path):
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
    parent = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    stamp = int(time.time())
    commit = (
        f"tree {tree}\nparent {parent}\n"
        f"author A <a@example.com> {stamp} +0000\n"
        f"committer A <a@example.com> {stamp} +0000\n"
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n iQEz\n -----END PGP SIGNATURE-----\n"
        "\nsigned\n"
    )
    signed = subprocess.run(
        ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=repo, input=commit.encode(), capture_output=True, check=True,
    ).stdout.decode().strip()
    _git(repo, "update-ref", "HEAD", signed)
    marker = _sh_program(tmp_path, tmp_path / "gpg.sh", "gpg")
    _git(repo, "config", "log.showSignature", "true")
    _git(repo, "config", "gpg.program", str(tmp_path / "gpg.sh"))
    if not _plain_git_starts(repo, marker, "log", "--max-count=5", "--numstat", "--format="):
        pytest.skip("this git does not start gpg.program for log.showSignature")

    changes.clear_churn_cache()
    try:
        counts, status = changes.compute_file_churn_with_status(str(repo))
    finally:
        changes.clear_churn_cache()

    assert not marker.exists(), "the churn walk started gpg.program"
    assert status == changes.CHURN_OK and counts.get("app.py") == 2, (counts, status)


@POSIX_ONLY
def test_hooks_never_run_when_git_rewrites_the_index(repo, tmp_path):
    # Git rewrites the index when a file's stat data changed but its content
    # did not, and the index write runs post-index-change.
    same = repo / "same.py"
    same.write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "same.py")
    _git(repo, "commit", "-q", "-m", "third")
    marker = _sh_program(tmp_path, tmp_path / "hooks" / "post-index-change", "hook")
    _git(repo, "config", "core.hooksPath", str(tmp_path / "hooks"))
    stamp = [time.time()]

    def stat_dirty() -> None:
        stamp[0] += 30
        os.utime(same, (stamp[0], stamp[0]))

    stat_dirty()
    if not _plain_git_starts(repo, marker, "diff", "--unified=0", "HEAD", "--"):
        pytest.skip("this git does not run post-index-change from git diff")

    stat_dirty()
    assert changes.parse_git_diff_ranges(str(repo), "HEAD")
    assert not marker.exists(), "git diff ran a hook from core.hooksPath"


# ---------------------------------------------------------------------------
# A bare repository committed inside a checkout
# ---------------------------------------------------------------------------


@pytest.fixture
def embedded(tmp_path: Path) -> tuple[Path, Path]:
    """A clone of a repository that commits a bare repository under ``inner/``.

    Returns the clone and the marker its ``inner/config`` fsmonitor writes.
    """
    command, marker = _program(tmp_path, "embedded")
    outer = tmp_path / "outer"
    inner = outer / "inner"
    for folder in ("objects", "refs/heads", ".code-review-graph", "sub/.code-review-graph"):
        (inner / folder).mkdir(parents=True)
        (inner / folder / ".keep").write_text("", encoding="utf-8")
    (inner / ".code-review-graph" / "graph.db").write_text("", encoding="utf-8")
    (inner / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (inner / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n"
        f"\tfsmonitor = {_config_quote(command)}\n",
        encoding="utf-8",
    )
    (inner / "x.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    _git(tmp_path, "init", "-q", str(outer))
    _git(outer, "add", "-A")
    _git(outer, "commit", "-q", "-m", "init")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(outer), str(clone))
    return clone, marker


def test_embedded_bare_repository_is_refused(embedded):
    clone, marker = embedded
    inner = clone / "inner"
    if not _plain_git_starts(inner, marker, "ls-files", "--others", "--exclude-standard"):
        pytest.skip("this git does not use the committed bare repository")

    for root in (inner, inner / "sub"):
        assert _refused(lambda: build_or_update_graph(full_rebuild=True, repo_root=str(root)))
        assert _refused(lambda: query_graph("callers_of", "x", repo_root=str(root)))
        assert _refused(lambda: detect_changes_func(repo_root=str(root)))
    assert not marker.exists(), "a tool used the committed bare repository"

    # The edit hook does not pick it either, whatever the git version.
    assert hook_update._toplevel(inner) is None
    assert hook_update._update_target(_hook_payload(clone, inner / "x.py")) is None
    assert not marker.exists()

    assert _validate_repo_root(clone) == clone.resolve()
    for root in (inner, inner / "sub"):
        with pytest.raises(ValueError, match="bare"):
            _validate_repo_root(root)
    runner = _runner()
    assert runner.enclosing_bare_git_dir(inner / "sub") == inner.resolve()
    assert runner.enclosing_bare_git_dir(clone) is None
    runner.run_git(["ls-files", "--others"], cwd=inner / "sub", capture_output=True)
    assert not marker.exists(), "run_git used the committed bare repository"


def test_linked_and_bare_clone_worktrees_still_work(repo, tmp_path):
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "third")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", str(linked))
    bare = tmp_path / "bare.git"
    _git(tmp_path, "clone", "-q", "--bare", str(repo), str(bare))
    inside_bare = bare / "main-tree"
    _git(bare, "worktree", "add", "-q", str(inside_bare))

    for root in (linked, inside_bare):
        assert _validate_repo_root(root) == root.resolve()
        assert _runner().enclosing_bare_git_dir(root) is None
        assert get_all_tracked_files(root) == ["app.py"]
        _build(root)


def test_global_fsmonitor_setting_still_lists_files(repo, tmp_path):
    _git(repo, "config", "--global", "core.fsmonitor", "true")
    (repo / "new.py").write_text("def new():\n    return 1\n", encoding="utf-8")

    assert get_all_tracked_files(repo) == ["app.py"]
    _build(repo)
    answer = query_graph("file_summary", "new.py", repo_root=str(repo))
    assert answer["status"] == "ok", answer


# ---------------------------------------------------------------------------
# The runner itself
# ---------------------------------------------------------------------------


def test_every_command_turns_off_repo_programs():
    argv = _runner().git_argv(["ls-files", "-z"])
    assert argv[:2] == ["git", "--no-pager"]
    options = list(zip(argv[2::2], argv[3::2]))
    settings = {value for flag, value in options if flag == "-c"}
    assert {
        "core.fsmonitor=",
        "safe.bareRepository=explicit",
        "log.showSignature=false",
        f"core.hooksPath={os.devnull}",
    } <= settings
    assert argv[-2:] == ["ls-files", "-z"]


def test_rev_parse_keeps_the_real_hooks_path():
    """``rev-parse --git-path hooks`` must name the folder git really uses."""
    argv = _runner().git_argv(["rev-parse", "--git-path", "hooks"])
    assert not any(part.startswith("core.hooksPath") for part in argv)
    assert "core.fsmonitor=" in argv


@pytest.mark.parametrize("command", ["diff", "log", "show"])
def test_diff_commands_turn_off_external_diff_and_textconv(command):
    argv = _runner().git_argv(["-c", "core.quotepath=off", command, "HEAD"])
    at = argv.index(command)
    assert argv[at - 2:at] == ["-c", "core.quotepath=off"]
    assert argv[at + 1:at + 3] == ["--no-ext-diff", "--no-textconv"]
    assert argv[-1] == "HEAD"
    assert "--no-ext-diff" not in _runner().git_argv(["ls-files"])


def test_run_git_closes_stdin_and_skips_prompts(monkeypatch):
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    git_runner = _runner()
    monkeypatch.setattr(git_runner.subprocess, "run", fake_run)
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    git_runner.run_git(["status"], cwd="/somewhere")
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["cwd"] == "/somewhere"
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert seen["env"]["GIT_OPTIONAL_LOCKS"] == "0"

    seen.clear()
    git_runner.run_git(["hash-object", "--stdin"], input=b"", env={"KEEP": "1"})
    assert "stdin" not in seen and seen["input"] == b""
    assert seen["env"]["KEEP"] == "1" and "PATH" not in seen["env"]


def test_no_git_command_bypasses_the_runner():
    """Every git argv in the package is built by ``git_runner``.

    The Codex skill script is copied out on its own, so it cannot import the
    runner; it must carry the same settings inline.
    """
    standalone = PACKAGE / "assets" / "code-review-graph" / "scripts" / "crg_readonly.py"
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.name == "git_runner.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
                continue
            first = node.elts[0]
            if not (isinstance(first, ast.Constant) and first.value == "git"):
                continue
            values = [e.value for e in node.elts if isinstance(e, ast.Constant)]
            if path == standalone and {
                "core.fsmonitor=", "safe.bareRepository=explicit"
            } <= set(values):
                continue
            offenders.append(f"{path.relative_to(PACKAGE)}:{node.lineno}")
    assert not offenders, f"git run outside git_runner.run_git: {offenders}"


@pytest.mark.parametrize("base", ["--no-index", "-Oorder.txt", "HEAD\n"])
def test_review_refuses_a_base_that_git_reads_as_an_option(repo, monkeypatch, base):
    def fail(*_args, **_kwargs):
        raise AssertionError("git ran with an unsafe base")

    monkeypatch.setattr(changes, "run_git", fail, raising=False)
    monkeypatch.setattr(changes.subprocess, "run", fail)
    assert changes.parse_git_diff_ranges(str(repo), base) == {}
    assert changes._old_side_nodes(None, str(repo), base, "app.py", "app.py") is None
