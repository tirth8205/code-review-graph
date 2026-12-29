"""The git hooks update the graph in the background.

post-checkout, post-merge, post-rewrite and pre-commit used to run ``update``
while Git waited, so a branch switch, a pull or a commit on a large repository
paused for as long as the parse took. They now run ``hook-sync``, which starts
the update in a detached, low-priority process. That process logs to
``hook-sync.log`` in the graph's data folder, stops after ``CRG_HOOK_TIMEOUT``
seconds when that is set, and queues at most one more update behind the one
that runs, so hooks that fire back to back never start a pile of updates.

Every update works out flows and communities too, as ``update`` did. The
sync hooks return at once. The pre-commit hook waits a few seconds at most, so
its risk summary reads a fresh graph when the update is quick, a commit never
waits long, and the hook says so when the summary may be behind. Before it
ends, an update runs again when HEAD or the changed files moved while it ran,
as an edit hook skips while it holds the write lock.

Added in PR #1361.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from code_review_graph import doctor, hook_update, skills, uninstall
from code_review_graph.flows import get_flows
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


def _all_pids(repo: Path) -> set[int]:
    """Every process that wrote to the log."""
    return {int(pid) for pid in re.findall(r"\[pid (\d+)\]", _log(repo))}


def _settle(repo: Path, before: set[int]) -> None:
    """Wait until the update a hook just started has ended, and any it queued behind.

    That update writes a line soon after it starts (``wait``, ``skip`` or
    ``start``). From then until it ends it holds the wait slot or the run slot,
    and it takes the run slot before it lets the wait slot go. So once a new
    process has logged, and the wait slot and then the run slot are free,
    nothing is left to run. Counting ``done`` lines is not enough: an update
    runs again when a commit lands while it runs.
    """

    def ended() -> bool:
        if not _all_pids(repo) - before:
            return False
        for name in (hook_update._SYNC_WAIT_LOCK, hook_update._SYNC_RUN_LOCK):
            slot = _slot(repo, name)
            if not slot.try_acquire():
                return False
            slot.release()
        return True

    _wait_for(ended, "the background update to end")


def _git_and_settle(repo: Path, *args: str) -> None:
    """Run a git command that fires a sync hook, and wait for its update to end."""
    before = _all_pids(repo)
    _git(repo, *args)
    _settle(repo, before)


def _graph_files(repo: Path) -> set[str]:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        return {Path(path).name for path in store.get_all_files()}


def _recorded_head(repo: Path) -> str:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        return store.get_metadata("git_head_sha") or ""


def _postprocess_level(repo: Path) -> str:
    """The level of the last update that worked out flows and communities."""
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        return store.get_metadata("postprocess_level") or ""


def _flow_names(repo: Path) -> set[str]:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        return {flow["name"] for flow in get_flows(store)}


def _grouped_functions(repo: Path, name: str) -> set[str]:
    """The functions in the file called ``name`` that belong to a community."""
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        return {
            node.name for node in store.get_all_nodes()
            if Path(node.file_path).name == name and node.kind == "Function"
            and store.get_node_community_id(node.id) is not None
        }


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


def test_pre_commit_waits_a_few_seconds_at_most_then_shows_the_summary() -> None:
    block = skills._git_hook_block(skills._PATH_HOOK_PROGRAM)
    start = 'crg_hook_cli hook-sync --max-wait 5 --repo "$crg_hook_root" || true'
    summary = 'crg_hook_cli detect-changes --brief --repo "$crg_hook_root" || true'
    assert start in block
    assert block.index(start) < block.index(summary)
    assert "update --quiet" not in block
    assert skills._PRE_COMMIT_MAX_WAIT_SECONDS == 5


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
        {"GIT_INDEX_FILE": "/repo/.git/next-index-1.lock", "KEEP": "1",
         hook_update._SYNC_LOG_ENV: "/elsewhere.log"}
    )
    assert "GIT_INDEX_FILE" not in env
    assert hook_update._SYNC_LOG_ENV not in env
    assert env["KEEP"] == "1"
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_worker_env_names_the_log_its_output_goes_to(tmp_path: Path) -> None:
    log = tmp_path / "hook-sync.log"
    env = hook_update.sync_worker_env({}, log=log)
    assert env[hook_update._SYNC_LOG_ENV] == str(log)


class _FakeProcess:
    """A started update that ends with ``code`` after ``runs_for`` seconds, or never."""

    def __init__(self, runs_for: float | None = 0.0, code: int = 0) -> None:
        self.runs_for = runs_for
        self.code = code
        self.waits: list[float | None] = []

    def wait(self, timeout: float | None = None) -> int:
        self.waits.append(timeout)
        if self.runs_for is None or (timeout is not None and self.runs_for > timeout):
            raise subprocess.TimeoutExpired("hook-sync", timeout or 0)
        return self.code


def _fake_popen(
    monkeypatch: pytest.MonkeyPatch, refuse=None, process: _FakeProcess | None = None
) -> list[tuple[list[str], dict]]:
    calls: list[tuple[list[str], dict]] = []
    real_popen = subprocess.Popen

    def popen(argv, **kwargs):
        if "hook-sync" not in argv:
            # Not the update: git, which the data-folder check runs.
            return real_popen(argv, **kwargs)
        calls.append((argv, kwargs))
        if refuse is not None and refuse(kwargs):
            raise PermissionError(5, "Access is denied")
        return process if process is not None else _FakeProcess()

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
    assert kwargs["env"][hook_update._SYNC_LOG_ENV] == str(log)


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


def test_pre_commit_waits_for_a_quick_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    process = _FakeProcess(runs_for=1.0)
    calls = _fake_popen(monkeypatch, process=process)

    assert hook_update.start_sync_update(tmp_path, max_wait=5) == 0

    [(argv, _kwargs)] = calls
    assert argv == hook_update.sync_worker_argv(tmp_path)
    assert process.waits == [5]
    assert capsys.readouterr().err == ""


def test_pre_commit_leaves_a_slow_update_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The commit goes on after ``max_wait``; the update finishes in the background."""
    process = _FakeProcess(runs_for=None)
    _fake_popen(monkeypatch, process=process)

    assert hook_update.start_sync_update(tmp_path, max_wait=5) == 0

    assert process.waits == [5]
    assert "the graph update goes on in the background" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("code", "says"),
    [
        (hook_update.SYNC_SKIPPED_EXIT, "the graph update goes on in the background"),
        (1, "the graph update did not finish (see hook-sync.log)"),
        (hook_update.SYNC_TIMEOUT_EXIT, "the graph update did not finish (see hook-sync.log)"),
    ],
)
def test_pre_commit_says_so_when_its_update_did_not_finish(
    code: int, says: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An update that stopped at once, as one already waiting does the work, or failed."""
    _fake_popen(monkeypatch, process=_FakeProcess(runs_for=0.1, code=code))

    assert hook_update.start_sync_update(tmp_path, max_wait=5) == 0

    err = capsys.readouterr().err
    assert says in err
    assert "so the risk summary may miss your newest changes" in err


def test_pre_commit_never_updates_in_the_foreground(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """That update would wait for the write lock with no limit."""
    _fake_popen(monkeypatch, refuse=lambda kw: True)
    monkeypatch.setattr(
        hook_update, "run_sync_worker", lambda *a, **k: pytest.fail("updated in the foreground")
    )

    assert hook_update.start_sync_update(tmp_path, max_wait=5) == 0

    assert "the risk summary uses the graph as it is" in capsys.readouterr().err


def test_sync_hooks_do_not_wait_at_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    process = _FakeProcess(runs_for=None)
    _fake_popen(monkeypatch, process=process)

    assert hook_update.start_sync_update(tmp_path) == 0

    assert process.waits == []


@pytest.mark.parametrize("raw", ["-1", "soon", "nan", "inf"])
def test_max_wait_must_be_a_number_of_seconds(raw: str) -> None:
    from code_review_graph import cli

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["hook-sync", "--max-wait", raw])
    assert cli.build_parser().parse_args(["hook-sync", "--max-wait", "2.5"]).max_wait == 2.5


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


def test_each_log_line_is_one_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lines from updates that log at the same time must not mix."""

    class Recorder:
        def __init__(self) -> None:
            self.writes: list[str] = []

        def write(self, text: str) -> int:
            self.writes.append(text)
            return len(text)

        def flush(self) -> None:
            pass

    recorder = Recorder()
    monkeypatch.setattr(hook_update.sys, "stderr", recorder)

    hook_update._note("done", "in 0.1s: ok")

    [line] = recorder.writes
    assert line.endswith("] done: in 0.1s: ok\n")
    assert line.count("\n") == 1


_LOG_ONE_LINE = """
import sys
sys.path.insert(0, sys.argv[1])
from code_review_graph import hook_update
hook_update._write_output_at_log_end()
hook_update._note("done", "second")
"""


@pytest.mark.parametrize("named", [True, False])
def test_update_output_goes_to_the_end_of_the_log(tmp_path: Path, named: bool) -> None:
    """A log handle passed down writes where it stands, as on Windows; the update appends.

    The handle here is opened at the start of the log without append, as the
    handle Windows hands a child writes: at its own position. Without the log's
    name the line lands on top of the one already there.
    """
    log = tmp_path / "hook-sync.log"
    log.write_bytes(b"0000-00-00 00:00:00 [pid 1] done: first\n")
    env = {**os.environ}
    env.pop(hook_update._SYNC_LOG_ENV, None)
    if named:
        env[hook_update._SYNC_LOG_ENV] = str(log)
    with open(log, "r+b") as stale:
        subprocess.run(
            [sys.executable, "-c", _LOG_ONE_LINE, str(Path(hook_update.__file__).parents[1])],
            stdin=subprocess.DEVNULL, stdout=stale, stderr=stale, env=env,
            check=True, timeout=60,
        )
    lines = log.read_text(encoding="utf-8").splitlines()
    if named:
        assert lines[0].endswith("] done: first")
        assert lines[1].endswith("] done: second")
    else:
        assert not any(line.endswith("] done: first") for line in lines)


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
    assert err.count("] start: updating the graph of") == 1
    assert err.count("] done: in ") == 1, "nothing changed while it ran, so one run"
    assert "b.py" in _graph_files(repo)
    assert _recorded_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert "CRG_PARSE_EXECUTOR" not in os.environ


@needs_git
def test_worker_skips_when_an_update_is_already_waiting(repo: Path, capsys) -> None:
    waiting = _slot(repo, hook_update._SYNC_WAIT_LOCK)
    assert waiting.try_acquire()
    try:
        assert (
            hook_update.run_sync_worker(repo, lower_priority=False)
            == hook_update.SYNC_SKIPPED_EXIT
        )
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
    monkeypatch.setattr(
        hook_update, "_sync_once", lambda root: pytest.fail("updated")
    )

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
def test_worker_logs_any_error_as_a_fail_line(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """``doctor`` reads the fail line, whatever the error was."""

    def broken(root: Path) -> dict:
        raise ValueError("an error nobody expected")

    monkeypatch.setattr(hook_update, "_sync_once", broken)

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 1

    [fail] = [line for line in capsys.readouterr().err.splitlines() if "] fail: " in line]
    assert fail.endswith("ValueError: an error nobody expected")
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    assert running.try_acquire(), "the run slot was let go"
    running.release()


@needs_git
@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_worker_lets_a_stop_through(
    stop: type[BaseException], repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def stopped(root: Path) -> dict:
        raise stop()

    monkeypatch.setattr(hook_update, "_sync_once", stopped)

    with pytest.raises(stop):
        hook_update.run_sync_worker(repo, lower_priority=False)
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    assert running.try_acquire(), "the run slot was let go"
    running.release()


@needs_git
def test_every_update_works_out_flows_too(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from code_review_graph.tools import build

    asked: list[str] = []

    def record(**kwargs) -> dict:
        asked.append(kwargs["postprocess"])
        return {"status": "ok", "summary": "ok"}

    monkeypatch.setattr(build, "build_or_update_graph", record)

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 0
    assert asked == ["full"]


@needs_git
def test_worker_runs_again_when_files_change_under_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """An edit made while it runs is picked up: the edit hook skipped it."""
    real = hook_update._sync_once
    runs: list[int] = []

    def edit_while_running(root: Path) -> dict:
        result = real(root)
        runs.append(1)
        if len(runs) == 1:
            (repo / "a.py").write_text("def alpha():\n    return 10\n", encoding="utf-8")
            (repo / "late.py").write_text("def late():\n    return 5\n", encoding="utf-8")
        return result

    monkeypatch.setattr(hook_update, "_sync_once", edit_while_running)

    assert hook_update.run_sync_worker(repo, lower_priority=False) == 0

    err = capsys.readouterr().err
    assert err.count("] done: ") == 2
    assert "] start: updating again: files changed while the last update ran" in err
    assert "late.py" in _graph_files(repo)


@needs_git
def test_a_second_edit_to_a_changed_file_counts_as_a_change(repo: Path) -> None:
    (repo / "a.py").write_text("def alpha():\n    return 10\n", encoding="utf-8")
    first = hook_update._tree_state(repo)
    assert hook_update._tree_state(repo) == first, "nothing moved"

    # The same status, the same size: only the time tells them apart.
    (repo / "a.py").write_text("def alpha():\n    return 20\n", encoding="utf-8")
    info = (repo / "a.py").stat()
    os.utime(repo / "a.py", ns=(info.st_atime_ns, info.st_mtime_ns + 10_000_000))
    second = hook_update._tree_state(repo)
    assert second[0] == first[0]
    assert second != first


@needs_git
def test_files_git_ignores_are_not_a_change(repo: Path) -> None:
    """The graph's own folder changes with every update."""
    before = hook_update._tree_state(repo)
    (repo / ".code-review-graph" / "scratch.txt").write_text("x\n", encoding="utf-8")
    assert hook_update._tree_state(repo) == before


@needs_git
def test_a_long_summary_is_cut_short_in_the_log(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr(
        hook_update, "_sync_once",
        lambda root: {"status": "ok", "summary": "x" * 10_000},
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
def test_commit_never_waits_for_the_write_lock_and_its_update_lands_later(repo: Path) -> None:
    """The pre-commit hook waits a few seconds at most, then the commit goes on.

    The update it started finishes once the write lock is free, and the graph
    then records the commit that landed while it waited.
    """
    assert skills.install_git_hook(repo) is not None
    (repo / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")
    _git(repo, "add", "b.py")
    writer = WriteLock(repo / ".code-review-graph" / "graph.db")
    assert writer.acquire()  # the update cannot finish while this holds it
    try:
        started = time.monotonic()
        commit = _git(repo, "commit", "-q", "-m", "add b")
        took = time.monotonic() - started
        assert "the graph update goes on in the background" in commit.stderr
        assert took < 60, f"git waited {took:.1f}s for the pre-commit hook"
        assert not _outcomes(repo, "done")
        assert "b.py" not in _graph_files(repo)
    finally:
        writer.release()

    _wait_for(lambda: "b.py" in _graph_files(repo), "the update to land")
    _wait_for(
        lambda: _recorded_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip(),
        "the graph to record the commit",
    )


@needs_git
@posix_only
@pytest.mark.parametrize("hook", ["post-merge", "post-rewrite"])
def test_merge_and_rebase_update_in_the_background(repo: Path, hook: str) -> None:
    _git_and_settle(repo, "checkout", "-q", "-b", "side")
    _commit_without_hooks(repo, "side.py", "def side():\n    return 3\n")
    _git_and_settle(repo, "checkout", "-q", "main")
    _commit_without_hooks(repo, "main.py", "def main_side():\n    return 4\n")
    if hook == "post-rewrite":
        _git_and_settle(repo, "checkout", "-q", "side")
    # No update runs now, so only the hook below can bring main.py in.
    assert "main.py" not in _graph_files(repo)
    if hook == "post-merge":
        _git(repo, "merge", "-q", "--no-edit", "side")
    else:
        _git(repo, "rebase", "-q", "main")

    _wait_for(lambda: {"side.py", "main.py"} <= _graph_files(repo), "the graph to follow")
    _wait_for(
        lambda: _recorded_head(repo) == _git(repo, "rev-parse", "HEAD").stdout.strip(),
        "the graph to record HEAD",
    )


_APP = "def helper():\n    return 1\n\n\ndef main():\n    return helper()\n"
_EXTRA = (
    "from app import helper\n\n\ndef deep():\n    return helper()\n\n\n"
    "def run_job():\n    return deep()\n"
)


@needs_git
@posix_only
def test_a_checkout_brings_in_the_flows_of_the_new_code(repo: Path) -> None:
    """The sync hooks work out flows and communities, as the ``update`` they ran did.

    An update without them left the flows of the files a checkout brought in
    missing, and a later update saw those files as unchanged, so they stayed
    missing until a full build.
    """
    _commit_without_hooks(repo, "app.py", _APP)
    _commit_without_hooks(repo, "extra.py", _EXTRA)
    _git(repo, "branch", "feature")
    _git(repo, "reset", "-q", "--hard", "HEAD~1")  # runs no hook
    result = build_or_update_graph(full_rebuild=True, repo_root=str(repo), postprocess="full")
    assert result["status"] == "ok", result
    assert "main" in _flow_names(repo)
    assert "run_job" not in _flow_names(repo)

    _git_and_settle(repo, "checkout", "-q", "feature")

    assert "extra.py" in _graph_files(repo)
    assert "run_job" in _flow_names(repo)
    assert _grouped_functions(repo, "extra.py") == {"deep", "run_job"}


@needs_git
def test_pre_commit_says_so_when_an_update_already_waits(repo: Path) -> None:
    """Its update stops at once: the one waiting does the work, flows included.

    The risk summary then reads the graph as it is, so the hook says so.
    """
    assert _postprocess_level(repo) != "full"
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    assert running.try_acquire()  # an update that never ends, until released
    try:
        _start(repo)  # a sync hook's update, which queues behind it
        _wait_for(lambda: _outcomes(repo, "wait"), "the update to queue")
        (repo / "b.py").write_text("def beta():\n    return 2\n", encoding="utf-8")
        _git(repo, "add", "b.py")
        started = time.monotonic()
        pre_commit = subprocess.run(
            [sys.executable, "-P", "-m", "code_review_graph", "hook-sync",
             "--max-wait", "30", "--repo", str(repo)],
            cwd=str(repo), check=True, capture_output=True, text=True, timeout=60,
        )
        took = time.monotonic() - started
        assert took < 30, "it stopped at once rather than wait"
        assert "the graph update goes on in the background" in pre_commit.stderr
        assert "so the risk summary may miss your newest changes" in pre_commit.stderr
        assert len(_outcomes(repo, "skip")) == 1
        assert not _outcomes(repo, "start")
    finally:
        running.release()

    _wait_for(lambda: _outcomes(repo, "done"), "the queued update")
    assert "b.py" in _graph_files(repo)
    assert _postprocess_level(repo) == "full"


@needs_git
def test_hooks_fired_back_to_back_run_one_update(repo: Path) -> None:
    """One update runs, one waits, and the rest stop at once: they add nothing."""
    _commit_without_hooks(repo, "b.py", "def beta():\n    return 2\n")
    running = _slot(repo, hook_update._SYNC_RUN_LOCK)
    assert running.try_acquire()
    try:
        for _ in range(4):
            assert _start(repo) < 30
        # Every update writes its line at the end of the log, on Windows too,
        # so none is lost to another written at the same time.
        _wait_for(
            lambda: len(_outcomes(repo, "wait")) + len(_outcomes(repo, "skip")) >= 4,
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
    _wait_for(lambda: len(_outcomes(repo, "done")) >= 2, "a later update")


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

    _wait_for(lambda: len(_outcomes(repo, "done")) >= 2, "a second run for the new HEAD")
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
def test_doctor_says_an_older_pre_commit_hook_makes_git_wait(repo: Path) -> None:
    hook = skills.install_git_hook(repo)
    assert hook is not None
    assert not any(
        "while Git waits" in message for _s, message in _git_findings(doctor.diagnose(repo))
    )
    text = hook.read_text(encoding="utf-8")
    hook.write_text(
        text.replace(
            "crg_hook_cli hook-sync --max-wait 5 --repo",
            "crg_hook_cli update --quiet --repo",
        ),
        encoding="utf-8",
    )
    assert (
        doctor.INFO,
        "The git pre-commit hook updates the graph while Git waits. Run "
        "code-review-graph install again to update it in the background instead.",
    ) in _git_findings(doctor.diagnose(repo))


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
