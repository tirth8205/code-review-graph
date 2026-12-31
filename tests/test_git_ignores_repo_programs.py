"""Git, as code-review-graph runs it, turns off the program keys in a repository's config.

code-review-graph runs git in folders that an MCP client or an edit hook
names. Some git config keys name a program for git to start. Every git
command goes through :mod:`code_review_graph.git_runner`, which turns these
off: ``core.fsmonitor``, ``diff.external``, ``diff.<driver>.textconv``,
``gpg.program`` (with ``log.showSignature``), the hooks under
``core.hooksPath``, and the fetch a partial clone makes for a missing object.
Filter drivers are not among them. A folder that git reads as a bare
repository (one committed inside a checkout, say) is refused as
``repo_root``, on every git version.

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


def _refused_as_bare(call) -> bool:
    """True when a tool refused its ``repo_root`` as a bare repository."""
    try:
        result = call()
    except ValueError as exc:
        return "bare" in str(exc)
    return result.get("status") == "error" and "bare" in json.dumps(result)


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


@pytest.fixture
def partial_clone(repo, tmp_path) -> tuple[Path, Path]:
    """A blob-less clone of ``repo`` whose remote names a program to fetch with.

    ``HEAD~1``'s ``app.py`` is missing, so a diff against it makes plain git
    fetch it, and the fetch starts ``remote.origin.uploadpack``. The clone's
    config also sets ``protocol.file.allow=always``, which beats a plain
    ``protocol.allow=never``. Returns the clone and the program's marker.
    """
    _git(repo, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "partial"
    try:
        _git(tmp_path, "clone", "-q", "--no-local", "--filter=blob:none", repo.as_uri(), str(clone))
    except subprocess.CalledProcessError as exc:
        pytest.skip(f"this git cannot make a partial clone: {exc.stderr!r}")
    command, marker = _program(tmp_path, "uploadpack")
    _git(clone, "config", "remote.origin.uploadpack", command)
    _git(clone, "config", "protocol.file.allow", "always")
    missing = _git(clone, "rev-list", "--objects", "--missing=print", "HEAD~1").stdout
    if not any(line.startswith(b"?") for line in missing.splitlines()):
        pytest.skip("the partial clone holds every blob")
    if not _plain_git_starts(clone, marker, "diff", "--unified=0", "HEAD~1", "--"):
        pytest.skip("this git does not fetch a missing blob through uploadpack")
    return clone, marker


@pytest.mark.parametrize("left_on", ["both", "settings only", "environment only"])
def test_partial_clone_never_fetches_a_missing_object(partial_clone, monkeypatch, left_on):
    """No git command fetches, so the remote's programs never start.

    ``GIT_NO_LAZY_FETCH`` stops it on git 2.44 and later; the
    ``protocol.*.allow`` settings stop it on older git. Each holds alone.
    """
    clone, marker = partial_clone
    git_runner = _runner()
    if left_on == "settings only":
        monkeypatch.setattr(git_runner, "_NO_FETCH_ENV", {})
    elif left_on == "environment only":
        version = _git(clone, "version").stdout.decode().split()[2]
        if tuple(int(part) for part in version.split(".")[:2]) < (2, 44):
            pytest.skip("GIT_NO_LAZY_FETCH needs git 2.44")
        monkeypatch.setattr(git_runner, "_NO_FETCH", ())

    assert changes.parse_git_diff_ranges(str(clone), "HEAD~1") == {}
    assert changes._old_side_nodes(None, str(clone), "HEAD~1", "app.py", "app.py") is None
    changes.clear_churn_cache()
    try:
        changes.compute_file_churn_with_status(str(clone))
    finally:
        changes.clear_churn_cache()
    assert not marker.exists(), "a missing object was fetched through the remote's program"


def test_fetch_commands_keep_their_transports():
    """``clone`` and ``fetch`` (the benchmarks use them) may still reach a remote."""
    git_runner = _runner()
    for command in ("clone", "fetch"):
        argv = git_runner.git_argv([command, "https://example.invalid/x.git"])
        assert not any(part.startswith("protocol.") for part in argv), argv
        assert "GIT_NO_LAZY_FETCH" not in git_runner.git_env(fetch=True)
    argv = git_runner.git_argv(["diff", "HEAD"])
    assert "protocol.allow=never" in argv and "protocol.file.allow=never" in argv
    assert git_runner.git_env()["GIT_NO_LAZY_FETCH"] == "1"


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


#: Folders git takes as a repository though they are not the plain
#: ``HEAD`` file, ``objects/`` and ``refs/`` folders: git's own test checks
#: ``HEAD`` with lstat and readlink, ``objects`` and ``refs`` with
#: ``access(X_OK)``, and follows a ``commondir`` file.
BARE_LAYOUTS = ["plain", "head symlink to nothing", "objects and refs files", "commondir"]


def _bare_layout(base: Path, layout: str, command: str) -> Path:
    """Make ``base/inner``, which git reads as a bare repository, and return it.

    Its config (in ``base/store`` for the commondir layout) has the work tree
    at ``inner`` and ``core.fsmonitor`` set to ``command``.
    """
    inner = base / "inner"
    (inner / "sub" / ".code-review-graph").mkdir(parents=True)
    (inner / ".code-review-graph").mkdir()
    (inner / "x.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    fsmonitor = f"\tfsmonitor = {_config_quote(command)}\n"
    if layout == "commondir":
        store = base / "store"
        (store / "objects").mkdir(parents=True)
        (store / "refs").mkdir()
        (inner / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (inner / "commondir").write_text("../store\n", encoding="utf-8")
        # Git takes core.worktree from a linked work tree's own config only.
        (store / "config").write_text(
            "[core]\n\trepositoryformatversion = 1\n\tbare = false\n"
            f"{fsmonitor}[extensions]\n\tworktreeConfig = true\n",
            encoding="utf-8",
        )
        (inner / "config.worktree").write_text("[core]\n\tworktree = .\n", encoding="utf-8")
        return inner
    if layout == "head symlink to nothing":
        try:
            os.symlink("refs/heads/main", inner / "HEAD")
        except (OSError, NotImplementedError):
            pytest.skip("this system cannot make a symlink")
    else:
        (inner / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    if layout == "objects and refs files":
        for name in ("objects", "refs"):
            (inner / name).write_text("", encoding="utf-8")
            (inner / name).chmod(0o755)
    else:
        (inner / "objects").mkdir()
        (inner / "refs").mkdir()
    (inner / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n" + fsmonitor,
        encoding="utf-8",
    )
    return inner


def _git_takes_as_repository(folder: Path, inner: Path) -> bool:
    """True when git, bare repositories allowed, takes ``inner`` as the repository."""
    result = subprocess.run(
        ["git", "-c", "safe.bareRepository=all", "rev-parse", "--absolute-git-dir"],
        cwd=folder, capture_output=True, text=True, stdin=subprocess.DEVNULL,
    )
    return result.returncode == 0 and Path(result.stdout.strip()).resolve() == inner.resolve()


@pytest.mark.parametrize("layout", BARE_LAYOUTS)
def test_walk_up_finds_every_bare_layout_git_reads(repo, tmp_path, layout):
    command, _marker = _program(tmp_path, "layout")
    inner = _bare_layout(repo / "vendor", layout, command)
    if not _git_takes_as_repository(inner / "sub", inner):
        pytest.skip(f"this git does not read the {layout} layout as a repository")

    runner = _runner()
    assert runner.enclosing_bare_git_dir(inner / "sub") == inner.resolve()
    assert runner.enclosing_bare_git_dir(inner) == inner.resolve()
    assert runner.enclosing_bare_git_dir(repo) is None
    for root in (inner, inner / "sub"):
        with pytest.raises(ValueError, match="bare"):
            _validate_repo_root(root)


@pytest.mark.parametrize("layout", BARE_LAYOUTS)
def test_bare_layouts_are_refused_where_git_ignores_safe_bare_repository(
    repo, tmp_path, monkeypatch, layout
):
    """Git before 2.38 ignores ``safe.bareRepository``; the walk-up check alone must hold."""
    command, marker = _program(tmp_path, "old-git")
    inner = _bare_layout(repo / "vendor", layout, command)
    if not _git_takes_as_repository(inner / "sub", inner):
        pytest.skip(f"this git does not read the {layout} layout as a repository")
    git_runner = _runner()
    monkeypatch.setattr(
        git_runner,
        "_SETTINGS",
        tuple(s for s in git_runner._SETTINGS if not s.startswith("safe.bareRepository")),
    )

    for root in (inner, inner / "sub"):
        assert _refused_as_bare(
            lambda: build_or_update_graph(full_rebuild=True, repo_root=str(root))
        )
        assert _refused_as_bare(lambda: query_graph("callers_of", "x", repo_root=str(root)))
        assert _refused_as_bare(lambda: detect_changes_func(repo_root=str(root)))
    assert hook_update._toplevel(inner) is None
    assert hook_update._toplevel(inner / "sub") is None
    assert hook_update._update_target(_hook_payload(inner, inner / "x.py")) is None
    assert not marker.exists(), "a tool used a bare repository found by walking up"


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


def _fsmonitor_settings(argv: list[str]) -> list[str]:
    return [part for part in argv if part.startswith("core.fsmonitor")]


def _stop_fsmonitor_daemon(repo: Path) -> None:
    """Stop git's built-in monitor if a test started one (macOS and Windows)."""
    subprocess.run(
        ["git", "fsmonitor--daemon", "stop"],
        cwd=repo, capture_output=True, stdin=subprocess.DEVNULL,
    )


def test_global_fsmonitor_setting_still_lists_files(repo, tmp_path):
    """A user's ``core.fsmonitor=true`` keeps git's built-in monitor on, and
    the repository's own program still never starts."""
    _git(repo, "config", "--global", "core.fsmonitor", "true")
    command, marker = _program(tmp_path, "local-fsmonitor")
    _git(repo, "config", "core.fsmonitor", command)
    _runner()._fsmonitor_settings.clear()
    (repo / "new.py").write_text("def new():\n    return 1\n", encoding="utf-8")

    try:
        assert get_all_tracked_files(repo) == ["app.py"]
        _build(repo)
        answer = query_graph("file_summary", "new.py", repo_root=str(repo))
        assert answer["status"] == "ok", answer
        assert "1 source file(s) untracked by git" not in json.dumps(answer)
    finally:
        _stop_fsmonitor_daemon(repo)
    assert not marker.exists(), "the repository's own core.fsmonitor started"


@pytest.mark.parametrize(
    ("scope", "value", "expected"),
    [
        ("--global", "true", "core.fsmonitor=true"),
        ("--global", "yes", "core.fsmonitor=true"),
        ("--global", "false", "core.fsmonitor="),
        ("--global", "/usr/local/bin/watcher", "core.fsmonitor="),
        ("--local", "true", "core.fsmonitor="),
    ],
)
def test_only_the_users_own_builtin_fsmonitor_is_kept(repo, scope, value, expected):
    """``true`` means git's built-in monitor, which starts git itself.

    Only the user's global or system config counts: a program path is never
    kept, and neither is anything the repository's own config says.
    """
    _git(repo, "config", scope, "core.fsmonitor", value)
    git_runner = _runner()
    git_runner._fsmonitor_settings.clear()
    try:
        assert _fsmonitor_settings(git_runner.git_argv(["status"])) == [expected]
        result = git_runner.run_git(["status", "--porcelain"], cwd=repo, capture_output=True)
        assert result.returncode == 0, result.stderr
    finally:
        _stop_fsmonitor_daemon(repo)


def test_the_users_fsmonitor_is_read_once_per_set_of_config_files(repo, monkeypatch):
    git_runner = _runner()
    git_runner._fsmonitor_settings.clear()
    calls = []
    real = git_runner._run_lookup

    def counting(argv, **kwargs):
        calls.append(argv)
        return real(argv, **kwargs)

    monkeypatch.setattr(git_runner, "_run_lookup", counting)
    for _ in range(3):
        git_runner.run_git(["status"], cwd=repo, capture_output=True)
    asked = len(calls)
    assert 1 <= asked <= 2, calls
    git_runner.run_git(["status"], cwd=repo, capture_output=True, env={**os.environ, "HOME": "x"})
    assert len(calls) > asked, "a different global config was not read"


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
        "protocol.allow=never",
    } <= settings
    assert argv[-2:] == ["ls-files", "-z"]


def test_hooks_folder_is_an_absolute_path_that_cannot_exist():
    """On Windows ``os.devnull`` is the relative ``nul``, read against the work tree."""
    argv = _runner().git_argv(["status"])
    (hooks,) = [part.split("=", 1)[1] for part in argv if part.startswith("core.hooksPath=")]
    assert os.path.isabs(hooks), hooks
    assert Path(hooks).parent.is_file(), "the hooks folder could exist"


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


#: Calls that start a program named at run time, by file and function. Each
#: was read to check it never starts git. A new one fails the guard below
#: until it is read and added here.
REVIEWED_RUNTIME_PROGRAMS = {
    ("changes.py", "parse_svn_diff_ranges"),  # svn
    ("daemon.py", "_start_watcher"),  # code-review-graph watch
    ("daemon.py", "_initial_build"),  # code-review-graph build
    ("doctor.py", "_run_quietly"),  # code-review-graph --version, uv tool list
    ("hook_update.py", "start_sync_update"),  # this Python: hook-sync --foreground
    ("multi_worktree.py", "start"),  # code-review-graph serve
    ("parser.py", "_run_parser_load_probe"),  # python -c, the grammar load probe
    ("pending_updates.py", "start_background_update"),  # code-review-graph update
    ("plugin_server.py", "_start"),  # python -m code_review_graph.plugin_server --index
    ("skills.py", "_detect_opencode_major_version"),  # opencode --version
    ("assets/code-review-graph/scripts/crg_readonly.py", "main"),  # code-review-graph
}

#: Functions that start a program, by module. ``os.exec*`` and
#: ``os.spawn*`` count too.
_LAUNCHES = {
    "subprocess": {
        "run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput",
    },
    "os": {"system", "popen"},
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
}


def _is_git(value: object) -> bool:
    """True for ``git``, a path to it, or a command line that starts with it."""
    if not isinstance(value, str) or not value.strip():
        return False
    program = value.split()[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return program in {"git", "git.exe"}


def _is_launch(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        module = func.value.id
        if module == "os" and func.attr.startswith(("exec", "spawn")):
            return True
        return func.attr in _LAUNCHES.get(module, ())
    return isinstance(func, ast.Name) and func.id in {"Popen", "check_output", "check_call"}


def _program_is_literal(argv: ast.expr) -> bool:
    """True when the program a launch starts is written in the source."""
    if isinstance(argv, ast.Constant):
        return True
    if isinstance(argv, (ast.List, ast.Tuple)) and argv.elts:
        first = argv.elts[0]
        return isinstance(first, ast.Constant) or ast.unparse(first) == "sys.executable"
    return False


def _git_launches(source: str) -> tuple[list[int], set[str]]:
    """Lines in ``source`` that start git, and functions that start a program named at run time."""
    tree = ast.parse(source)
    owner: dict[ast.AST, str] = {}

    def visit(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            is_function = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            inner = child.name if is_function else name
            owner[child] = inner
            visit(child, inner)

    visit(tree, "<module>")
    git_lines: list[int] = []
    runtime: set[str] = set()
    for node in ast.walk(tree):
        # ["git", ...] anywhere: an argv built here and run elsewhere.
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            first = node.elts[0]
            if isinstance(first, ast.Constant) and _is_git(first.value):
                git_lines.append(node.lineno)
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        first_arg = node.args[0] if node.args else None
        literal = first_arg.value if isinstance(first_arg, ast.Constant) else None
        # shutil.which("git"), "git status".split(), shlex.split("git status")
        if name in {"which", "split"} and _is_git(literal):
            git_lines.append(node.lineno)
        if name == "split" and isinstance(func, ast.Attribute):
            receiver = func.value
            if isinstance(receiver, ast.Constant) and _is_git(receiver.value):
                git_lines.append(node.lineno)
        if _is_launch(node):
            if first_arg is None or not _program_is_literal(first_arg):
                runtime.add(owner[node])
            elif _is_git(literal):
                git_lines.append(node.lineno)
    return git_lines, runtime


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess\nsubprocess.run(['git', 'status'])\n",
        "import subprocess\nsubprocess.run(('/usr/bin/git', 'status'))\n",
        "import subprocess, shutil\nsubprocess.run([shutil.which('git'), 'status'])\n",
        "import subprocess\nsubprocess.run('git status --porcelain'.split())\n",
        "import shlex, subprocess\nsubprocess.run(shlex.split('git status'))\n",
        "import os\nos.system('git status')\n",
        "import subprocess\ndef f(cmd):\n    subprocess.Popen(cmd)\n",
        "import subprocess\nGIT = 'C:/Git/bin/git.exe'\n"
        "def f():\n    subprocess.run([GIT, 'status'])\n",
    ],
)
def test_the_guard_sees_git_however_it_is_named(source):
    git_lines, runtime = _git_launches(source)
    assert git_lines or runtime, source


def test_no_git_command_bypasses_the_runner():
    """Every git argv in the package is built by ``git_runner``.

    The Codex skill script is copied out on its own, so it cannot import the
    runner; its one ``rev-parse`` carries the runner's main settings inline.
    """
    standalone = PACKAGE / "assets" / "code-review-graph" / "scripts" / "crg_readonly.py"
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.name == "git_runner.py":
            continue
        source = path.read_text(encoding="utf-8")
        relative = path.relative_to(PACKAGE).as_posix()
        git_lines, runtime = _git_launches(source)
        if path == standalone and len(git_lines) == 1 and {
            "core.fsmonitor=", "safe.bareRepository=explicit"
        } <= {node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant)}:
            git_lines = []
        offenders += [f"{relative}:{line}" for line in git_lines]
        offenders += [
            f"{relative}:{name} (program named at run time; read it, then add it to "
            "REVIEWED_RUNTIME_PROGRAMS)"
            for name in sorted(runtime)
            if (relative, name) not in REVIEWED_RUNTIME_PROGRAMS
        ]
    assert not offenders, f"git run outside git_runner.run_git: {offenders}"


@pytest.mark.parametrize("base", ["--no-index", "-Oorder.txt", "HEAD\n"])
def test_review_refuses_a_base_that_git_reads_as_an_option(repo, monkeypatch, base):
    def fail(*_args, **_kwargs):
        raise AssertionError("git ran with an unsafe base")

    monkeypatch.setattr(changes, "run_git", fail, raising=False)
    monkeypatch.setattr(changes.subprocess, "run", fail)
    assert changes.parse_git_diff_ranges(str(repo), base) == {}
    assert changes._old_side_nodes(None, str(repo), base, "app.py", "app.py") is None
