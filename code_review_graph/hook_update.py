"""Graph updates for hooks: agent edit hooks and the Git hooks.

An edit hook acts on the repository that holds the edited file, not on the
directory the agent was started in. One session can sit in a folder of sibling
repositories, in an outer repository with nested ones, or in the main checkout
while it edits a linked worktree; in each case the right graph is the one next
to the file (#311).

The Git hooks (post-checkout, post-merge, post-rewrite and pre-commit) run
``hook-sync``, which updates the graph in the background so Git does not wait
for it; pre-commit waits a few seconds at most. See :func:`start_sync_update`.
"""

from __future__ import annotations

import errno
import json
import logging
import math
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

from .data_links import is_link as _is_link
from .git_runner import enclosing_bare_git_dir, run_git
from .locking import open_data_file

logger = logging.getLogger(__name__)

# Keys an edit tool uses for the file it changed: ``file_path`` for Claude
# Code's Edit, Write and MultiEdit, ``notebook_path`` for its NotebookEdit.
_FILE_PATH_KEYS = ("file_path", "notebook_path")


def _payload_cwd(payload: Any) -> Path | None:
    if not isinstance(payload, dict):
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    path = Path(cwd)
    if not path.is_absolute() or not path.is_dir():
        return None
    return path.resolve()


def _payload_file(payload: Any, cwd: Path | None) -> Path | None:
    """Return the file the tool call changed, when the payload names one.

    A relative path is read against the payload ``cwd``, and ignored without
    one, so a guess about where the file lives can never pick a repository.
    """
    if not isinstance(payload, dict):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    for key in _FILE_PATH_KEYS:
        value = tool_input.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        path = Path(value)
        if not path.is_absolute():
            if cwd is None:
                return None
            path = cwd / path
        try:
            return path.resolve()
        except (OSError, RuntimeError):
            return None
    return None


def _git(directory: Path, *args: str) -> str | None:
    try:
        result = run_git(
            args,
            cwd=directory,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip()


def _home_seen_from_below(directory: Path, root: Path) -> bool:
    """True when ``root`` is the home folder and ``directory`` is below it.

    A home folder kept in Git (dotfiles) is not the repository of every folder
    under it, so the hooks pass over it there, as the CLI does (#1255).
    """
    from .incremental import _enclosing_home

    home = _enclosing_home(directory)
    return home is not None and root == home


def _toplevel(directory: Path, allow: Path | None = None) -> Path | None:
    """Return the work tree that holds ``directory``: the innermost one.

    A work tree whose repository is a bare one found by walking up is not
    used, on any git version: see :func:`enclosing_bare_git_dir`. Nor is a
    home folder repository seen from a folder below it, unless it is
    ``allow``, the repository of a session started in the home folder.
    """
    root = _git(directory, "rev-parse", "--show-toplevel")
    if not root:
        return None
    resolved = Path(root).resolve()
    if enclosing_bare_git_dir(directory) is not None or enclosing_bare_git_dir(resolved):
        return None
    if resolved != allow and _home_seen_from_below(directory, resolved):
        return None
    return resolved


def _superproject(repo_root: Path) -> Path | None:
    """Return the repository this one is a submodule of, if it is one.

    A nested repository that is not a submodule, and a linked worktree, are
    checkouts of their own: the outer repository's graph never holds their
    files, so they have no superproject here.
    """
    root = _git(repo_root, "rev-parse", "--show-superproject-working-tree")
    return Path(root).resolve() if root else None


def _recorded_root(db_path: Path) -> Path | None:
    """The repository root a graph says it was built for, read without writing."""
    # As in GraphStore: ``immutable`` reads a checkpointed WAL database
    # without creating its ``-shm`` sidecar.
    sidecars = (db_path.with_name(db_path.name + s) for s in ("-wal", "-shm"))
    query = "mode=ro" if any(p.exists() for p in sidecars) else "mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?{query}", uri=True, timeout=1)
        try:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?", ("repo_root",)
            ).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return None
    if not row or not isinstance(row[0], str) or not row[0]:
        return None
    try:
        return Path(row[0]).resolve()
    except (OSError, RuntimeError):
        return None


def _has_graph(repo_root: Path) -> bool:
    """True when ``repo_root`` has a graph of its own.

    A graph in the default data directory, or at the legacy
    ``.code-review-graph.db`` that the update migrates, is the repository's.
    One anywhere else (``CRG_DATA_DIR`` or a registered ``--data-dir``) can be
    the database every repository resolves to, so it counts only when it
    records this repository as the one it was built for.
    """
    from .incremental import get_db_path

    try:
        db_path = get_db_path(repo_root, read_only=True)
        default_dir = (repo_root / ".code-review-graph").resolve()
        if db_path.parent.resolve() == default_dir:
            return db_path.is_file() or (repo_root / ".code-review-graph.db").is_file()
        return db_path.is_file() and _recorded_root(db_path) == repo_root.resolve()
    except (OSError, ValueError):
        return False


def _existing_dir(path: Path) -> Path | None:
    """The nearest existing directory at or above ``path``."""
    for candidate in (path, *path.parents):
        if candidate.is_dir():
            return candidate
    return None


def _repo_for_file(
    path: Path, session_repo: Path | None, existing_only: bool = False
) -> Path | None:
    """Pick the graph to update for an edit to ``path``.

    The repository that holds the file is the answer when it already has a
    graph, or when it is the session's own repository, which is updated (and
    built on first use) exactly as before, unless ``existing_only`` says to
    build nothing. Any other repository is left alone, so an edit somewhere
    else on disk cannot start a build there. A submodule with no graph of its
    own hands the edit to its superproject, whose graph can hold the
    submodule's files. A home folder repository is used for a file below home
    only by a session started in the home folder itself (#1255).
    """
    start = _existing_dir(path.parent)
    if start is None:
        return None
    repo = _toplevel(start, allow=session_repo)
    seen: set[Path] = set()
    while repo is not None and repo not in seen:
        if (repo == session_repo and not existing_only) or _has_graph(repo):
            return repo
        seen.add(repo)
        repo = _superproject(repo)
        if repo is not None and repo != session_repo and _home_seen_from_below(start, repo):
            return None
    return None


def _read_payload() -> Any:
    """Read the event JSON as bytes, so json finds the UTF-8 hosts write.

    On Windows a text-mode stdin decodes a pipe with the ANSI code page.
    """
    try:
        return json.loads(getattr(sys.stdin, "buffer", sys.stdin).read())
    except (json.JSONDecodeError, OSError, ValueError):
        return None


def _session_repo(payload: Any) -> Path | None:
    cwd = _payload_cwd(payload)
    return _toplevel(cwd) if cwd is not None else None


def _hook_repo() -> Path | None:
    """The repository named by the payload ``cwd``, for the status hook."""
    return _session_repo(_read_payload())


def _update_target(payload: Any, existing_only: bool = False) -> Path | None:
    """The repository an edit hook should update, or None to do nothing."""
    session_repo = _session_repo(payload)
    edited = _payload_file(payload, _payload_cwd(payload))
    if edited is None:
        if existing_only and session_repo is not None and not _has_graph(session_repo):
            return None
        return session_repo
    return _repo_for_file(edited, session_repo, existing_only)


def _edited_files(payload: Any) -> list[str] | None:
    """The file the tool call changed, for the note an update leaves if it skips.

    None (a shell command, say) makes that note ask for a rescan instead.
    """
    edited = _payload_file(payload, _payload_cwd(payload))
    return [str(edited)] if edited is not None else None


def run_update_hook(existing_only: bool = False) -> None:
    """Update the graph of the repository that holds the edited file.

    Without a file path in the payload (a shell command, for example) the
    repository named by a valid payload ``cwd`` is updated, as before. With
    ``existing_only`` a repository with no graph is left alone rather than
    built: the Codex hook asks for that, as Codex builds a graph only when the
    user asks for one.
    """
    payload = _read_payload()
    repo_root = _update_target(payload, existing_only)
    if repo_root is None:
        return
    _update_repo(repo_root, _edited_files(payload))


def _update_repo(repo_root: Path, edited_files: list[str] | None = None) -> None:
    from .tools._common import trusted_repo_root
    from .tools.build import build_or_update_graph

    # The host's session folder, or a graph that already exists, picked this
    # repository. No tool call did, so it may be any folder. When another
    # write holds the lock, the update stands down and leaves a note naming
    # *edited_files*, so that write updates the graph again for this edit.
    named: dict[str, Any] = {"edited_files": edited_files} if edited_files else {}
    try:
        with trusted_repo_root(repo_root):
            result = build_or_update_graph(
                full_rebuild=False, repo_root=str(repo_root), postprocess="minimal", **named
            )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    if result.get("status") == "error":
        print(f"Error: {result.get('summary', 'update failed')}", file=sys.stderr)
        sys.exit(1)


def run_status_hook() -> None:
    """Delegate to the normal status command for a valid hook payload cwd.

    Status only informs. A repository with no graph is normal, so its
    diagnostic is enough and the session start must not report a failed hook.
    """
    repo_root = _hook_repo()
    if repo_root is None:
        return
    try:
        subprocess.run(["code-review-graph", "status", "--repo", str(repo_root)], check=False)
    except OSError as exc:
        print(f"Error: {exc}", file=sys.stderr)


# --- The Git hooks: update in the background ---------------------------------
#
# post-checkout, post-merge, post-rewrite and pre-commit used to run ``update``
# while Git waited, so a branch switch, a pull or a commit paused for as long
# as the parse took. They now run ``hook-sync``, which starts the update in a
# process of its own. That process is:
#
# - detached: a new session on POSIX, a hidden console of its own on Windows
#   (so the git commands it runs open no windows either). It holds none of
#   Git's pipes, so Git does not wait for it, and closing the terminal does not
#   stop it;
# - at low priority: ``nice`` 10 on POSIX, BELOW_NORMAL_PRIORITY_CLASS on
#   Windows;
# - a full update, flows and communities included, as the ``update`` the hooks
#   ran before. With less, a later update sees the files a checkout or pull
#   brought in as unchanged, so their flows would stay missing;
# - stopped after ``CRG_HOOK_TIMEOUT`` seconds, when that is set;
# - logged to ``hook-sync.log`` in the graph's data folder.
#
# The sync hooks return at once. The pre-commit hook needs a fresh graph for
# its risk summary, so it waits for the update, but never longer than
# ``--max-wait`` seconds: after that the summary reads the graph as it is, and
# the update goes on in the background. The hook then says so, and also when
# its update failed or stopped because one already waiting will do the work
# (see :func:`_wait_for_update`). The hook itself never takes the
# graph's write lock, so it never waits for one.
#
# Hooks that fire back to back must not start a pile of updates. Two lock files
# in the data folder make a queue one deep: ``hook-sync.run.lock`` is held by
# the update that runs, ``hook-sync.wait.lock`` by the one update waiting for
# it. Another finds the wait slot taken and stops at once: the waiting update
# has not looked at the working tree yet, so it will see that change too. These
# locks work on Windows too, so only one background update runs at a time
# there as well.
#
# The update also takes the graph's write lock (see ``locking``) and waits for
# it, so it neither skips nor overlaps an edit hook or ``watch``. An edit hook
# that fires while it holds that lock skips, and a commit can land while it
# runs, so before it ends it looks at HEAD and at the files Git sees as
# changed (with their sizes and times), and runs again when either moved.
#
# Windows has no write lock (``locking`` needs ``flock``), so there an edit
# hook, ``watch`` or an ``update`` run by hand can still write at the same time
# as a background update. SQLite keeps each write whole.
#
# Both lock files are released by the operating system when the process ends,
# however it ends, so a killed update never blocks the next one.

#: The log the background update writes, in the graph's data folder.
SYNC_LOG_NAME = "hook-sync.log"
#: Seconds a background update may run before it is stopped. Unset, empty or
#: ``0`` means no limit.
SYNC_TIMEOUT_ENV = "CRG_HOOK_TIMEOUT"
# Set for the update ``start_sync_update`` starts: the log its output goes to.
_SYNC_LOG_ENV = "CRG_HOOK_SYNC_LOG"

_SYNC_RUN_LOCK = "hook-sync.run.lock"
_SYNC_WAIT_LOCK = "hook-sync.wait.lock"
# Past this size the log moves to ``hook-sync.log.1`` and a new one starts.
_SYNC_LOG_MAX_BYTES = 1024 * 1024
# Most characters of an update's summary that go in the log.
_SYNC_SUMMARY_CHARS = 500
_SYNC_NICE = 10
_SYNC_POLL_SECONDS = 0.2
# One run, and up to two more when HEAD or files change while it runs.
_SYNC_MAX_ROUNDS = 3
# The exit status ``timeout(1)`` uses for a command it stopped.
SYNC_TIMEOUT_EXIT = 124
#: The exit status of an update that stopped because one already waiting will
#: do its work: ``EX_TEMPFAIL``, as ``update`` uses when another write holds
#: the lock.
SYNC_SKIPPED_EXIT = 75

# Windows process creation flags, spelled out so every platform can check them.
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_CREATE_NO_WINDOW = 0x08000000

# Errors that mean "another process holds this lock", as against a broken one.
_LOCK_HELD_ERRNOS = frozenset(
    {errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLOCK", errno.EDEADLK)}
)

def _try_lock(handle: Any) -> bool:
    """Lock ``handle`` without waiting. False when another holder has it."""
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in _LOCK_HELD_ERRNOS:
                return False
            raise
        return True
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in _LOCK_HELD_ERRNOS:
            return False
        raise
    return True


def _unlock(handle: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class SlotLock:
    """An exclusive lock on one file, on POSIX and on Windows.

    ``flock`` on POSIX, a one-byte ``msvcrt.locking`` range on Windows. Both
    belong to the open file, so the operating system drops the lock when the
    process ends, however it ends. A lock file that cannot be opened or locked
    at all, a link among them (see :func:`open_data_file`), counts as taken by
    this process: the update then runs as it did before there was a queue,
    rather than not at all.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle: Any = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def try_acquire(self) -> bool:
        """Take the lock if it is free. True when this process may go on."""
        if self._handle is not None:
            return True
        try:
            fd = open_data_file(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT)
            handle = os.fdopen(fd, "a+b")  # held until release()
        except OSError as exc:
            logger.warning("Cannot open the lock file %s: %s", self.path, exc)
            return True
        try:
            locked = _try_lock(handle)
        except OSError as exc:
            handle.close()
            logger.warning("Cannot lock %s: %s", self.path, exc)
            return True
        if not locked:
            handle.close()
            return False
        self._handle = handle
        return True

    def acquire(self) -> None:
        """Wait until the lock is free, then take it."""
        while not self.try_acquire():
            time.sleep(_SYNC_POLL_SECONDS)

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            _unlock(handle)
        except OSError:  # pragma: no cover - closing releases it anyway
            pass
        handle.close()


def sync_timeout_seconds(raw: str | None = None) -> float | None:
    """The ``CRG_HOOK_TIMEOUT`` limit in seconds, or None for no limit."""
    if raw is None:
        raw = os.environ.get(SYNC_TIMEOUT_ENV)
    if raw is None or not raw.strip():
        return None
    try:
        seconds = float(raw)
    except ValueError:
        logger.warning("%s=%r is not a number of seconds; no time limit.", SYNC_TIMEOUT_ENV, raw)
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return seconds


def sync_data_dir(repo_root: Path) -> Path:
    """The graph's folder for the background update, made when missing.

    Raises ``OSError`` when the folder is a link. Only the default folder can
    be one, as a folder named by ``--data-dir`` or ``CRG_DATA_DIR`` is resolved
    first, and the default one comes with the checkout. Through it the update
    would write the graph, its lock and its log wherever the link points.
    """
    from .incremental import get_data_dir

    data_dir = get_data_dir(repo_root, create=False)
    if _is_link(data_dir):
        raise OSError(
            errno.ELOOP,
            "the graph's folder is a link, so the background update does not write there",
            str(data_dir),
        )
    return get_data_dir(repo_root)


def sync_log_path(repo_root: Path, *, create: bool = True) -> Path | None:
    """Where the background update for ``repo_root`` logs, or None when nowhere."""
    from .errors import CodeReviewGraphError
    from .incremental import get_data_dir

    try:
        data_dir = sync_data_dir(repo_root) if create else get_data_dir(repo_root, create=False)
    except (CodeReviewGraphError, OSError) as exc:
        logger.warning("No folder for the background update log: %s", exc)
        return None
    return data_dir / SYNC_LOG_NAME


def _open_sync_log(path: Path | None) -> IO[bytes]:
    """Open the log for appending, after moving a full one aside.

    A log that is a link, or sits in a data folder that is one, is not used
    (see :func:`open_data_file`): the output then goes nowhere.
    """
    if path is not None:
        try:
            info = os.lstat(path)
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_size > _SYNC_LOG_MAX_BYTES
                and not _is_link(path.parent)
            ):
                # Moves the name only, and a link at ``.1`` is replaced, not followed.
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:
            # Missing, or still open in a running update on Windows: append.
            pass
        try:
            fd = open_data_file(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            return os.fdopen(fd, "ab")  # the caller closes it
        except OSError as exc:
            logger.warning("Cannot write the background update log %s: %s", path, exc)
    return open(os.devnull, "ab")  # noqa: SIM115 - the caller closes it


def sync_worker_argv(repo_root: Path) -> list[str]:
    """The command line of the background update: this copy, in the foreground."""
    from .constants import python_cli_args

    return [
        sys.executable, *python_cli_args(), "hook-sync", "--foreground",
        "--repo", str(repo_root),
    ]


def sync_worker_env(
    environ: dict[str, str] | None = None, *, log: Path | None = None
) -> dict[str, str]:
    """The environment of the background update.

    It runs after Git has exited, when a temporary index Git named for the hook
    may be gone, so it reads the repository's own index. ``log`` is the log its
    output goes to (see :func:`_write_output_at_log_end`).
    """
    env = dict(os.environ if environ is None else environ)
    env.pop("GIT_INDEX_FILE", None)
    env.pop(_SYNC_LOG_ENV, None)
    if log is not None:
        env[_SYNC_LOG_ENV] = str(log)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def detach_options(platform: str | None = None) -> list[dict[str, Any]]:
    """``Popen`` options that start the update apart from Git, in the order to try.

    On Windows the first also leaves a job object Git may run in, so closing
    the job does not stop the update; a job that forbids that refuses it, and
    the second tries without.
    """
    if (platform or sys.platform) == "win32":
        flags = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP | _BELOW_NORMAL_PRIORITY_CLASS
        return [
            {"creationflags": flags | _CREATE_BREAKAWAY_FROM_JOB},
            {"creationflags": flags},
        ]
    return [{"start_new_session": True}]


def start_sync_update(repo_root: Path, *, max_wait: float | None = None) -> int:
    """Start the graph update for a Git hook in the background.

    With ``max_wait`` (the pre-commit hook) it waits that many seconds at most
    for the update to finish, then returns and leaves it running. Without, it
    returns at once.

    When no process can be started the update runs here instead, as the hooks
    did before, at normal priority since Git now waits for it. Not with
    ``max_wait``: that update could wait for the write lock with no limit.
    """
    log_path = sync_log_path(repo_root)
    argv = sync_worker_argv(repo_root)
    env = sync_worker_env(log=log_path)
    error: OSError | None = None
    process: subprocess.Popen[bytes] | None = None
    with _open_sync_log(log_path) as log:
        for options in detach_options():
            try:
                process = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    cwd=str(repo_root),
                    env=env,
                    close_fds=True,
                    **options,
                )
            except OSError as exc:
                error = exc
                continue
            break
    if process is not None:
        if max_wait is not None:
            _wait_for_update(process, max_wait)
        return 0
    if max_wait is not None:
        print(
            f"code-review-graph: cannot start the graph update in the background ({error}); "
            "the risk summary uses the graph as it is.",
            file=sys.stderr,
        )
        return 0
    print(
        f"code-review-graph: cannot start the graph update in the background ({error}); "
        "updating now.",
        file=sys.stderr,
    )
    return run_sync_worker(repo_root, lower_priority=False)


def _wait_for_update(process: subprocess.Popen[bytes], seconds: float) -> None:
    """Wait ``seconds`` at most for the background update; it goes on after that.

    Unless it ended well in time, the risk summary that follows may read an
    old graph, so say so: when it still runs, when it stopped because an update
    already waiting will do the work, and when it failed.
    """
    try:
        code: int | None = process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        code = None
    if code == 0:
        return
    if code is None or code == SYNC_SKIPPED_EXIT:
        what = "the graph update goes on in the background"
    else:
        what = f"the graph update did not finish (see {SYNC_LOG_NAME})"
    print(
        f"code-review-graph: {what}, so the risk summary may miss your newest changes.",
        file=sys.stderr,
    )


def _write_output_at_log_end() -> None:
    """Send this process's output to the end of its log, however many write to it.

    On Windows the log handle ``start_sync_update`` passes down writes at its
    own file position, not at the end, so two updates writing at once would
    write over each other's lines. A handle opened here to append writes at
    the end each time. On POSIX the handle passed down already appends; this
    changes nothing there.

    The log is opened as :func:`open_data_file` allows. When it refuses, the
    output stays on the handle passed down, which ``start_sync_update`` opened
    the same way.
    """
    path = os.environ.pop(_SYNC_LOG_ENV, None)
    if not path:
        return
    try:
        fd = open_data_file(Path(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    except OSError as exc:
        logger.warning("Cannot open the background update log %s: %s", path, exc)
        return
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(fd, 1)
        os.dup2(fd, 2)
    except OSError as exc:
        logger.warning("Cannot write to the background update log %s: %s", path, exc)
    finally:
        os.close(fd)


def _log_text(text: str) -> str:
    """``text`` on one line: each character that does not print as ``\\u{...}``.

    Error text can hold a line break or a terminal escape. Written as it is,
    it could add a line that looks like another update's outcome.
    """
    if text.isprintable():
        return text
    return "".join(c if c.isprintable() else f"\\u{{{ord(c):04X}}}" for c in text)


def _note(outcome: str, message: str) -> None:
    """Write one log line: time, process, outcome, message.

    The whole line goes in one write, so lines from updates that log at the
    same time do not mix.
    """
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    sys.stderr.write(f"{stamp} [pid {os.getpid()}] {outcome}: {_log_text(message)}\n")
    sys.stderr.flush()


class OneLineFormatter(logging.Formatter):
    """Each record on one line, its traceback too, written as :func:`_note` writes.

    A warning can name a file from the repository, and error text can hold a
    line break or a terminal escape. Written as they are, either could add a
    line to the log that looks like another update's outcome.
    """

    def format(self, record: logging.LogRecord) -> str:
        return _log_text(super().format(record))


def log_to_stderr() -> None:
    """Send this process's warnings and errors to stderr, which is its log."""
    handler = logging.StreamHandler()
    handler.setFormatter(OneLineFormatter(
        "%(asctime)s [pid %(process)d] %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    ))
    logging.basicConfig(level=logging.WARNING, handlers=[handler])
    logging.captureWarnings(True)


def _lower_priority() -> None:
    """``nice`` this process on POSIX. Windows set the priority when it started it."""
    nice = getattr(os, "nice", None)
    if nice is None:
        return
    try:
        nice(_SYNC_NICE)
    except OSError as exc:  # pragma: no cover - nice only fails when not allowed
        logger.warning("Cannot lower the priority of the background update: %s", exc)


@contextmanager
def _parse_with_threads() -> Iterator[None]:
    """Parse with threads, so stopping the update leaves no worker processes behind."""
    previous = os.environ.get("CRG_PARSE_EXECUTOR")
    os.environ["CRG_PARSE_EXECUTOR"] = "thread"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("CRG_PARSE_EXECUTOR", None)
        else:
            os.environ["CRG_PARSE_EXECUTOR"] = previous


def _start_watchdog(seconds: float | None) -> threading.Timer | None:
    """Stop this process ``seconds`` from now.

    Nothing is lost: the lock files go with the process, SQLite rolls back the
    write in progress, and the graph's build state tells the next update what
    to finish.
    """
    if seconds is None:
        return None

    def _expire() -> None:
        _note(
            "timeout",
            f"stopped after {seconds:g}s ({SYNC_TIMEOUT_ENV}); the next update finishes the work",
        )
        os._exit(SYNC_TIMEOUT_EXIT)

    timer = threading.Timer(seconds, _expire)
    timer.daemon = True
    timer.start()
    return timer


def _head(repo_root: Path) -> str | None:
    return _git(repo_root, "rev-parse", "--verify", "-q", "HEAD")


_FileState = tuple[bytes, bytes, int, int]


def _changed_files(repo_root: Path) -> tuple[_FileState, ...] | None:
    """Each file Git sees as changed, with its status, size and time.

    The size and time catch a second edit to a file that was already changed,
    which leaves ``git status`` the same. Files Git ignores, the graph's own
    folder among them, are not listed. None when Git cannot tell.
    """
    try:
        result = run_git(
            ["status", "--porcelain", "-z", "--untracked-files=all"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    fields = result.stdout.split(b"\0")
    states: list[_FileState] = []
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        code, name = entry[:2], entry[3:]
        if b"R" in code or b"C" in code:
            index += 1  # the path it was renamed or copied from
        try:
            info = os.lstat(repo_root / os.fsdecode(name))
            size, mtime = info.st_size, info.st_mtime_ns
        except OSError:
            size = mtime = -1
        states.append((name, code, size, mtime))
    return tuple(states)


def _tree_state(repo_root: Path) -> tuple[str | None, tuple[_FileState, ...] | None]:
    """HEAD and the changed files: when either moves, the graph may be behind."""
    return _head(repo_root), _changed_files(repo_root)


def _sync_once(repo_root: Path) -> dict[str, Any]:
    from .tools._common import trusted_repo_root
    from .tools.build import build_or_update_graph

    # The Git hook named this repository, as it did when it ran ``update``.
    with trusted_repo_root(repo_root), _parse_with_threads():
        return build_or_update_graph(
            full_rebuild=False,
            repo_root=str(repo_root),
            postprocess="full",
            wait_for_lock=True,
        )


def _run_sync_rounds(repo_root: Path, data_dir: Path) -> int:
    from .errors import CodeReviewGraphError

    watchdog = _start_watchdog(sync_timeout_seconds())
    try:
        state = _tree_state(repo_root)
        reason = ""
        for round_number in range(_SYNC_MAX_ROUNDS):
            if _is_link(data_dir):
                # A checkout put a link there while this update waited.
                _note("fail", f"{data_dir} is now a link, so the update does not write there")
                return 1
            if not data_dir.is_dir():
                # ``uninstall`` or a hand removed it while this update waited:
                # building a new graph now would undo that.
                _note("skip", f"{data_dir} is gone, so there is no graph to update")
                return 0
            started = time.monotonic()
            _note("start", (
                f"updating the graph of {repo_root}" if round_number == 0
                else f"updating again: {reason} while the last update ran"
            ))
            try:
                result = _sync_once(repo_root)
            except (CodeReviewGraphError, RuntimeError, OSError, sqlite3.Error) as exc:
                _note("fail", f"after {time.monotonic() - started:.1f}s: {exc}")
                return 1
            except Exception as exc:
                # Any other error must still leave a fail line for ``doctor``.
                logger.error("The background update failed", exc_info=True)
                _note(
                    "fail",
                    f"after {time.monotonic() - started:.1f}s: {type(exc).__name__}: {exc}",
                )
                return 1
            summary = str(result.get("summary") or result.get("error") or "")
            if len(summary) > _SYNC_SUMMARY_CHARS:
                # A large change lists every file; the log needs the gist.
                summary = summary[: _SYNC_SUMMARY_CHARS - 3] + "..."
            if result.get("status") == "error":
                _note("fail", f"after {time.monotonic() - started:.1f}s: {summary}")
                return 1
            _note("done", f"in {time.monotonic() - started:.1f}s: {summary}")
            now = _tree_state(repo_root)
            if now == state:
                return 0
            reason = "HEAD moved" if now[0] != state[0] else "files changed"
            state = now
        _note("busy", "files still change; the next hook or update picks them up")
        return 0
    finally:
        if watchdog is not None:
            watchdog.cancel()


def run_sync_worker(repo_root: Path, *, lower_priority: bool = True) -> int:
    """Run the update a Git hook asked for, unless one already waiting covers it.

    Returns 0 when the graph is updated, :data:`SYNC_SKIPPED_EXIT` when an
    update already waiting will do it, and 1 when the update failed.
    """
    from .errors import CodeReviewGraphError

    _write_output_at_log_end()
    if lower_priority:
        _lower_priority()
    try:
        data_dir = sync_data_dir(repo_root)
    except (CodeReviewGraphError, OSError) as exc:
        _note("fail", str(exc))
        return 1
    waiting = SlotLock(data_dir / _SYNC_WAIT_LOCK)
    if not waiting.try_acquire():
        _note("skip", "an update is already waiting to run, and it will see this change")
        return SYNC_SKIPPED_EXIT
    running = SlotLock(data_dir / _SYNC_RUN_LOCK)
    try:
        if not running.try_acquire():
            _note("wait", "waiting for the update that is running")
            running.acquire()
    finally:
        # Only now: the next hook may skip only while this update has yet to
        # look at the working tree.
        waiting.release()
    try:
        return _run_sync_rounds(repo_root, data_dir)
    finally:
        running.release()


def _sync_root(repo: str | None) -> Path | None:
    if repo:
        root = Path(repo).expanduser().resolve()
        return root if root.is_dir() else None
    return _toplevel(Path.cwd())


def run_sync_hook(
    repo: str | None, *, foreground: bool = False, max_wait: float | None = None
) -> int:
    """The ``hook-sync`` command: update the graph for a Git hook."""
    root = _sync_root(repo)
    if root is None:
        where = f"--repo is not a folder: {repo}" if repo else "not inside a Git work tree"
        print(f"Error: {where}.", file=sys.stderr)
        return 1
    if foreground:
        return run_sync_worker(root)
    return start_sync_update(root, max_wait=max_wait)
