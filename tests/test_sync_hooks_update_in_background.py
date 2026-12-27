"""The post-checkout, post-merge and post-rewrite hooks update the graph in the background.

They used to run ``update`` while Git waited, so a branch switch or a pull on a
large repository paused for as long as the parse took. They now run
``hook-sync``, which starts the update in a detached, low-priority process with
``--skip-flows`` and returns at once. That process logs to ``hook-sync.log`` in
the graph's data folder, stops after ``CRG_HOOK_TIMEOUT`` seconds when that is
set, and queues at most one more update behind the one that runs, so hooks that
fire back to back never start a pile of updates.

The pre-commit hook still updates in the foreground: the commit's risk summary
and the graph's freshness right after a commit
(``test_graph_fresh_after_hooked_commit.py``) depend on it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from code_review_graph import doctor, hook_update, skills, uninstall
from code_review_graph.graph import GraphStore
from code_review_graph.locking import WriteLock
from code_review_graph.tools.build import build_or_update_graph

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process checks")

# Long enough for a slow CI machine to start Python and parse a tiny repository.
_WAIT_SECONDS = 90


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=str(repo), check=check, capture_output=True, text=True,
        timeout=60,
    )


def _isolate_git(monkeypatch: pytest.MonkeyPatch, hooks: Path) -> None:
    """Keep the developer's or runner's Git config, and hooks, out of the test."""
    settings = (
        ("core.hooksPath", str(hooks)),
        ("user.name", "CRG Hook Test"),
        ("user.email", "hook-tests@example.invalid"),
    )
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(len(settings)))
    for index, (key, value) in enumerate(settings):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{index}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{index}", value)


def _real_program() -> skills._HookProgram:
    """The hooks run this test's own Python, as they run the copy that ran install."""
    exe = skills._sh_single_quote(Path(sys.executable).as_posix())
    return skills._HookProgram(f"[ -x {exe} ]", f"{exe} -P -m code_review_graph")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Git repository with a built graph and the sync hooks installed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _isolate_git(monkeypatch, repo / ".git" / "hooks")
    monkeypatch.delenv(hook_update.SYNC_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv("CRG_HOOK_WORKTREES", raising=False)
    _git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text(".code-review-graph/\n", encoding="utf-8")
    (repo / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "first")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(repo), postprocess="none")
    assert result["status"] == "ok", result
    monkeypatch.setattr(skills, "_hook_program", _real_program)
    assert len(skills.install_git_sync_hooks(repo)) == 3
    return repo


def _commit_without_hooks(repo: Path, name: str, body: str) -> None:
    """A commit the graph does not know about yet (no pre-commit hook here)."""
    (repo / name).write_text(body, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"add {name}")


def _log(repo: Path) -> str:
    path = repo / ".code-review-graph" / hook_update.SYNC_LOG_NAME
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _outcomes(repo: Path, outcome: str) -> list[str]:
    return [line for line in _log(repo).splitlines() if f"] {outcome}: " in line]


def _pids(repo: Path, outcome: str) -> list[int]:
    return [int(line.split("[pid ", 1)[1].split("]", 1)[0]) for line in _outcomes(repo, outcome)]


def _wait_for(condition, what: str, seconds: float = _WAIT_SECONDS) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.1)


def _graph_files(repo: Path) -> set[str]:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        return {Path(path).name for path in store.get_all_files()}


def _recorded_head(repo: Path) -> str:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        return store.get_metadata("git_head_sha") or ""


def _slot(repo: Path, name: str) -> hook_update.SlotLock:
    return hook_update.SlotLock(repo / ".code-review-graph" / name)


def _start(repo: Path, env: dict[str, str] | None = None) -> float:
    """Run ``hook-sync`` as a hook would, and return how long it took."""
    started = time.monotonic()
    subprocess.run(
        [sys.executable, "-P", "-m", "code_review_graph", "hook-sync", "--repo", str(repo)],
        cwd=str(repo), check=True, capture_output=True, text=True, timeout=60,
        env=env,
    )
    return time.monotonic() - started


# ---------------------------------------------------------------------------
# The hook block
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", skills._GIT_SYNC_HOOK_NAMES)
def test_each_sync_hook_starts_the_background_update(name: str) -> None:
    block = skills._git_sync_hook_block(name, skills._PATH_HOOK_PROGRAM)
    assert 'crg_hook_cli hook-sync --repo "$crg_hook_root" || true' in block
    assert "update --quiet" not in block


def test_pre_commit_still_updates_in_the_foreground() -> None:
    """A commit's freshness depends on the update finishing before it."""
    block = skills._git_hook_block(skills._PATH_HOOK_PROGRAM)
    assert 'crg_hook_cli update --quiet --repo "$crg_hook_root" || true' in block
    assert "hook-sync" not in block


@needs_git
def test_uninstall_removes_the_background_block(repo: Path) -> None:
    hooks = repo / ".git" / "hooks"
    user = hooks / "post-merge"
    user.write_text(
        "#!/bin/sh\necho user\n" + skills._git_sync_hook_block("post-merge"), encoding="utf-8"
    )

    uninstall._remove_git_sync_hooks(repo, uninstall.UninstallReport(), dry_run=False)

    assert user.read_text(encoding="utf-8") == "#!/bin/sh\necho user\n"
    assert not (hooks / "post-checkout").exists()
    assert not (hooks / "post-rewrite").exists()


# ---------------------------------------------------------------------------
# How the background process is started
# ---------------------------------------------------------------------------


def test_posix_starts_the_update_in_a_new_session() -> None:
    assert hook_update.detach_options("linux") == [{"start_new_session": True}]
    assert hook_update.detach_options("darwin") == [{"start_new_session": True}]


def test_windows_starts_the_update_detached_at_below_normal_priority() -> None:
    options = hook_update.detach_options("win32")
    assert [set(option) for option in options] == [{"creationflags"}, {"creationflags"}]
    first, second = (option["creationflags"] for option in options)
    for flags in (first, second):
        assert flags & 0x00004000, "BELOW_NORMAL_PRIORITY_CLASS"
        assert flags & 0x08000000, "CREATE_NO_WINDOW: a hidden console of its own"
        assert flags & 0x00000200, "CREATE_NEW_PROCESS_GROUP: Ctrl+C in Git's console misses it"
        assert not flags & 0x00000008, "DETACHED_PROCESS would flash a window per git call"
    assert first & 0x01000000, "CREATE_BREAKAWAY_FROM_JOB, tried first"
    assert not second & 0x01000000, "and dropped when the job forbids it"


def test_worker_command_runs_this_copy_in_the_foreground(tmp_path: Path) -> None:
    assert hook_update.sync_worker_argv(tmp_path) == [
        sys.executable, "-P", "-m", "code_review_graph",
        "hook-sync", "--foreground", "--repo", str(tmp_path),
    ]


def test_worker_reads_the_repository_index_not_a_temporary_one() -> None:
    env = hook_update.sync_worker_env(
        {"GIT_INDEX_FILE": "/repo/.git/next-index-1.lock", "KEEP": "1"}
    )
    assert "GIT_INDEX_FILE" not in env
    assert env["KEEP"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"


def _fake_popen(monkeypatch: pytest.MonkeyPatch, refuse=None) -> list[tuple[list[str], dict]]:
    calls: list[tuple[list[str], dict]] = []

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        if refuse is not None and refuse(kwargs):
            raise PermissionError(5, "Access is denied")
        return object()

    monkeypatch.setattr(hook_update.subprocess, "Popen", popen)
    return calls


def test_windows_retries_without_breakaway_when_the_job_forbids_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    options = hook_update.detach_options("win32")
    monkeypatch.setattr(hook_update, "detach_options", lambda: options)
    monkeypatch.setenv("GIT_INDEX_FILE", "gone.lock")
    calls = _fake_popen(monkeypatch, refuse=lambda kw: kw["creationflags"] & 0x01000000)

    assert hook_update.start_sync_update(tmp_path) == 0

    assert len(calls) == 2
    argv, kwargs = calls[1]
    assert argv == hook_update.sync_worker_argv(tmp_path)
    assert kwargs["creationflags"] & 0x00004000
    assert not kwargs["creationflags"] & 0x01000000
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is kwargs["stderr"], "both go to the log, none to Git's pipes"
    assert kwargs["close_fds"] is True
    assert kwargs["cwd"] == str(tmp_path)
    assert "GIT_INDEX_FILE" not in kwargs["env"]
    assert "start_new_session" not in kwargs
    log = tmp_path / ".code-review-graph" / hook_update.SYNC_LOG_NAME
    assert log.is_file()


def test_posix_start_hands_git_nothing_to_wait_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    options = hook_update.detach_options("linux")
    monkeypatch.setattr(hook_update, "detach_options", lambda: options)
    calls = _fake_popen(monkeypatch)

    assert hook_update.start_sync_update(tmp_path) == 0

    [(argv, kwargs)] = calls
    assert kwargs["start_new_session"] is True
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is kwargs["stderr"]
    assert kwargs["close_fds"] is True


def test_when_nothing_can_start_it_updates_in_the_foreground(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_popen(monkeypatch, refuse=lambda kw: True)
    ran: list[tuple[Path, bool]] = []

    def worker(root: Path, *, lower_priority: bool = True) -> int:
        ran.append((root, lower_priority))
        return 0

    monkeypatch.setattr(hook_update, "run_sync_worker", worker)

    assert hook_update.start_sync_update(tmp_path) == 0

    # Git waits for this one, so it keeps its normal priority.
    assert ran == [(tmp_path, False)]
    assert "cannot start the graph update in the background" in capsys.readouterr().err


def test_a_full_log_moves_aside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_popen(monkeypatch)
    log = tmp_path / ".code-review-graph" / hook_update.SYNC_LOG_NAME
    log.parent.mkdir()
    log.write_bytes(b"x" * (hook_update._SYNC_LOG_MAX_BYTES + 1))

    hook_update.start_sync_update(tmp_path)

    assert log.with_name(log.name + ".1").stat().st_size == hook_update._SYNC_LOG_MAX_BYTES + 1
    assert log.stat().st_size == 0


def test_hook_sync_needs_a_folder(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert hook_update.run_sync_hook(str(tmp_path / "missing")) == 1
    assert "--repo is not a folder" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("raw", "seconds"),
    [(None, None), ("", None), ("  ", None), ("0", None), ("-5", None), ("soon", None),
     ("nan", None), ("inf", None), ("30", 30.0), ("2.5", 2.5)],
)
def test_timeout_setting(raw: str | None, seconds: float | None, monkeypatch) -> None:
    if raw is None:
        monkeypatch.delenv(hook_update.SYNC_TIMEOUT_ENV, raising=False)
    else:
        monkeypatch.setenv(hook_update.SYNC_TIMEOUT_ENV, raw)
    assert hook_update.sync_timeout_seconds() == seconds


def test_watchdog_stops_the_process(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    stopped: list[int] = []
    monkeypatch.setattr(hook_update.os, "_exit", stopped.append)
    assert hook_update._start_watchdog(None) is None

    timer = hook_update._start_watchdog(0.05)
    assert timer is not None
    timer.join(5)

    assert stopped == [hook_update.SYNC_TIMEOUT_EXIT]
    assert "] timeout: stopped after 0.05s (CRG_HOOK_TIMEOUT)" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


def test_slot_lock_is_exclusive_until_released(tmp_path: Path) -> None:
    first = hook_update.SlotLock(tmp_path / "slot.lock")
    second = hook_update.SlotLock(tmp_path / "slot.lock")
    assert first.try_acquire() and first.held
    assert not second.try_acquire() and not second.held
    first.release()
    assert second.try_acquire()
    second.release()


def test_slot_lock_that_cannot_open_does_not_stop_the_update(tmp_path: Path) -> None:
    lock = hook_update.SlotLock(tmp_path / "missing folder" / "slot.lock")
    assert lock.try_acquire()
    lock.release()


@needs_git
def test_worker_updates_once_and_logs_it(repo: Path, capsys) -> None:
    _commit_without_hooks(repo, "b.py", "def beta():\n    return 2\n")

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 0

    err = capsys.readouterr().err
    assert "] start: updating the graph of" in err
    assert "] done: in " in err
    assert "b.py" in _graph_files(repo)
    assert _recorded_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "CRG_PARSE_EXECUTOR" not in os.environ


@needs_git
def test_worker_skips_when_an_update_is_already_waiting(repo: Path, capsys) -> None:
    waiting = _slot(repo, hook_update._SYNC_WAIT_LOCK)
    assert waiting.try_acquire()
    try:
        assert hook_update.run_sync_worker(repo, lower_priority=False) == 0
    finally:
        waiting.release()
    err = capsys.readouterr().err
    assert "] skip: an update is already waiting to run" in err
    assert "] start:" not in err


@needs_git
def test_worker_runs_again_when_head_moved_under_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    heads = iter(["one", "two", "two", "two"])
    monkeypatch.setattr(hook_update, "_head", lambda root: next(heads))

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 0

    assert capsys.readouterr().err.count("] done: ") == 2


@needs_git
def test_worker_stops_after_three_runs_however_often_head_moves(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    count = iter(range(100))
    monkeypatch.setattr(hook_update, "_head", lambda root: str(next(count)))

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 0

    assert capsys.readouterr().err.count("] done: ") == 3


@needs_git
@posix_only
def test_worker_builds_nothing_once_the_graph_folder_is_gone(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """``uninstall`` while an update waited must not end with a new graph."""
    data_dir = repo / ".code-review-graph"

    def removed_meanwhile(root: Path) -> str:
        shutil.rmtree(data_dir)
        return "head"

    monkeypatch.setattr(hook_update, "_head", removed_meanwhile)
    monkeypatch.setattr(hook_update, "_sync_once", lambda root: pytest.fail("updated"))

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 0

    assert "is gone, so there is no graph to update" in capsys.readouterr().err
    assert not data_dir.exists()


@needs_git
@pytest.mark.parametrize("failure", ["raises", "error"])
def test_worker_logs_a_failed_update(
    failure: str, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def broken(root: Path) -> dict:
        if failure == "raises":
            raise RuntimeError("git went away")
        return {"status": "error", "summary": "Incremental update failed: git went away"}

    monkeypatch.setattr(hook_update, "_sync_once", broken)

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 1
    assert "] fail: after " in capsys.readouterr().err
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    assert running.try_acquire(), "the run slot was let go"
    running.release()


@needs_git
def test_a_long_summary_is_cut_short_in_the_log(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(
        hook_update, "_sync_once", lambda root: {"status": "ok", "summary": "x" * 10_000}
    )

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 0

    [done] = [line for line in capsys.readouterr().err.splitlines() if "] done: " in line]
    assert done.endswith("x...")
    assert len(done.split(": ", 2)[2]) == hook_update._SYNC_SUMMARY_CHARS


# ---------------------------------------------------------------------------
# Real hooks, real processes
# ---------------------------------------------------------------------------


@needs_git
@posix_only
def test_git_returns_at_once_and_the_update_finishes_later(repo: Path) -> None:
    _commit_without_hooks(repo, "b.py", "def beta():\n    return 2\n")
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    assert running.try_acquire()  # an update that never ends, until released
    try:
        started = time.monotonic()
        _git(repo, "checkout", "-q", "-b", "feature")
        took = time.monotonic() - started
        _wait_for(lambda: _outcomes(repo, "wait"), "the update to queue")
        # Git came back while the update could not even start.
        assert not _outcomes(repo, "done")
        assert "b.py" not in _graph_files(repo)
        assert took < 30, f"git waited {took:.1f}s for the hook"
    finally:
        running.release()

    _wait_for(lambda: _outcomes(repo, "done"), "the update to finish")
    assert "b.py" in _graph_files(repo)
    assert _recorded_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip()


@needs_git
@posix_only
@pytest.mark.parametrize("hook", ["post-merge", "post-rewrite"])
def test_merge_and_rebase_update_in_the_background(repo: Path, hook: str) -> None:
    _git(repo, "checkout", "-q", "-b", "side")
    _wait_for(lambda: _outcomes(repo, "done"), "the checkout update")
    _commit_without_hooks(repo, "side.py", "def side():\n    return 3\n")
    _git(repo, "checkout", "-q", "main")
    _wait_for(lambda: len(_outcomes(repo, "done")) == 2, "the second checkout update")
    _commit_without_hooks(repo, "main.py", "def main_side():\n    return 4\n")
    if hook == "post-merge":
        _git(repo, "merge", "-q", "--no-edit", "side")
    else:
        _git(repo, "checkout", "-q", "side")
        _wait_for(lambda: len(_outcomes(repo, "done")) == 3, "the third checkout update")
        _git(repo, "rebase", "-q", "main")

    _wait_for(lambda: {"side.py", "main.py"} <= _graph_files(repo), "the graph to follow")
    _wait_for(
        lambda: _recorded_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip(),
        "the graph to record HEAD",
    )


@needs_git
def test_hooks_fired_back_to_back_run_one_update(repo: Path) -> None:
    """One update runs, one waits, and the rest stop at once: they add nothing."""
    _commit_without_hooks(repo, "b.py", "def beta():\n    return 2\n")
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    assert running.try_acquire()
    try:
        for _ in range(4):
            assert _start(repo) < 30
        _wait_for(
            lambda: len(_outcomes(repo, "wait")) + len(_outcomes(repo, "skip")) == 4,
            "every hook-sync to queue or skip",
        )
        assert len(_outcomes(repo, "wait")) == 1
        assert len(_outcomes(repo, "skip")) == 3
        assert not _outcomes(repo, "start")
    finally:
        running.release()

    _wait_for(lambda: _outcomes(repo, "done"), "the queued update")
    time.sleep(0.5)
    assert len(_outcomes(repo, "start")) == 1
    assert "b.py" in _graph_files(repo)
    # The next hook finds the queue empty again.
    _start(repo)
    _wait_for(lambda: len(_outcomes(repo, "done")) == 2, "a later update")


@needs_git
@posix_only
def test_background_update_is_niced_in_its_own_session_and_leaves_no_zombie(
    repo: Path,
) -> None:
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    assert running.try_acquire()
    try:
        _start(repo)
        _wait_for(lambda: _outcomes(repo, "wait"), "the update to queue")
        [pid] = _pids(repo, "wait")
        assert os.getpriority(os.PRIO_PROCESS, pid) >= min(
            19, os.getpriority(os.PRIO_PROCESS, 0) + hook_update._SYNC_NICE
        )
        assert os.getsid(pid) == pid, "a session of its own: the terminal cannot stop it"
        assert os.getsid(pid) != os.getsid(0)
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)  # not this process's child to reap
    finally:
        running.release()

    _wait_for(lambda: _outcomes(repo, "done"), "the update to finish")

    def gone() -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        state = subprocess.run(
            ["ps", "-o", "stat=,ppid=", "-p", str(pid)],
            capture_output=True, text=True, check=False, timeout=30,
        ).stdout.split()
        if state and state[0].startswith("Z"):
            # Never this process's to reap: whatever adopted it does not reap.
            assert state[1:] != [str(os.getpid())]
            pytest.skip("this machine's init does not reap orphans")
        return False

    _wait_for(gone, "the finished update to leave no process behind", seconds=30)


@needs_git
@posix_only
def test_update_waits_for_the_graph_write_lock_and_follows_head(repo: Path) -> None:
    """It neither skips nor overlaps another writer, and a commit made meanwhile lands."""
    db = repo / ".code-review-graph" / "graph.db"
    writer = WriteLock(db)
    assert writer.acquire()
    try:
        _start(repo)
        _wait_for(lambda: _outcomes(repo, "start"), "the update to start")
        # HEAD moves while the update waits; the pre-commit update would have
        # skipped here, as this one holds the run slot.
        _commit_without_hooks(repo, "late.py", "def late():\n    return 5\n")
        time.sleep(1)
        assert not _outcomes(repo, "done"), "it waited for the write lock"
    finally:
        writer.release()

    _wait_for(lambda: len(_outcomes(repo, "done")) == 2, "a second run for the new HEAD")
    assert "late.py" in _graph_files(repo)
    assert _recorded_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "Skipped" not in _log(repo)


@needs_git
@posix_only
def test_timeout_stops_the_update_and_frees_the_queue(repo: Path) -> None:
    db = repo / ".code-review-graph" / "graph.db"
    writer = WriteLock(db)
    assert writer.acquire()  # the update can never finish
    try:
        env = {**os.environ, hook_update.SYNC_TIMEOUT_ENV: "1"}
        _start(repo, env=env)
        _wait_for(lambda: _outcomes(repo, "timeout"), "the time limit")
    finally:
        writer.release()
    [line] = _outcomes(repo, "timeout")
    assert "stopped after 1s (CRG_HOOK_TIMEOUT)" in line
    assert not _outcomes(repo, "done")
    # The stopped process took its locks with it.
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    _wait_for(running.try_acquire, "the run slot")
    running.release()


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def _git_findings(report: doctor.Report) -> list[tuple[str, str]]:
    return [(finding.status, finding.message) for finding in report.findings]


@needs_git
def test_doctor_lists_the_background_hooks_and_says_nothing_more(repo: Path) -> None:
    report = doctor.diagnose(repo)
    [git_hooks] = [hooks for hooks in report.hooks if hooks["where"] == "git"]
    assert git_hooks["events"] == ["post-checkout", "post-merge", "post-rewrite"]
    assert not any("while Git waits" in message for _s, message in _git_findings(report))


@needs_git
@pytest.mark.parametrize(
    ("older", "which"),
    [
        (("post-merge",), "git post-merge hook updates"),
        (skills._GIT_SYNC_HOOK_NAMES, "git post-checkout, post-merge, post-rewrite hooks update"),
    ],
)
def test_doctor_says_older_hooks_make_git_wait(
    repo: Path, older: tuple[str, ...], which: str
) -> None:
    for name in older:
        hook = repo / ".git" / "hooks" / name
        text = hook.read_text(encoding="utf-8")
        hook.write_text(
            text.replace("crg_hook_cli hook-sync --repo", "crg_hook_cli update --quiet --repo"),
            encoding="utf-8",
        )
    report = doctor.diagnose(repo)
    assert (
        doctor.INFO,
        f"The {which} the graph while Git waits. Run "
        "code-review-graph install again to update it in the background instead.",
    ) in _git_findings(report)


@needs_git
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [("done", None), ("fail", "failed: git went away"), ("timeout", "was stopped: stopped")],
)
def test_doctor_reports_the_last_background_update(
    repo: Path, outcome: str, expected: str | None
) -> None:
    log = repo / ".code-review-graph" / hook_update.SYNC_LOG_NAME
    lines = [
        "2026-12-17 10:00:00 [pid 10] fail: an older failure",
        "2026-12-17 10:00:01 [pid 11] start: updating the graph of /repo",
        {"done": "2026-12-17 10:00:02 [pid 11] done: in 0.1s: ok",
         "fail": "2026-12-17 10:00:02 [pid 11] fail: git went away",
         "timeout": "2026-12-17 10:00:02 [pid 11] timeout: stopped after 5s"}[outcome],
        "2026-12-17 10:00:03 [pid 12] skip: an update is already waiting to run",
    ]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    report = doctor.diagnose(repo)

    background = [
        finding for finding in report.findings if "background graph update" in finding.message
    ]
    if expected is None:
        assert background == []
        return
    [finding] = background
    assert finding.status == doctor.WARN
    assert expected in finding.message
    assert str(log) in (finding.fix or "")
