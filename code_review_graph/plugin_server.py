"""MCP server for the local desktop plugin: the graph, for repositories the user picked.

Run as: ``python -m code_review_graph.plugin_server --client chatgpt``

The desktop plugin bundles Python and this package, so its user never runs a
command. That changes who decides what may be read. ``code-review-graph serve``
trusts the folder it was started for; here an AI app starts the server and the
model fills in every argument, so a path in a tool call proves nothing about
what the user wants. A repository is readable only after the user allowed it in
a macOS window that no tool here can answer, and every later call names that
repository by the ID it was given.

Everything the plugin stores (the approvals, the graphs, the logs) is kept in its
own folder, apart from ``~/.code-review-graph`` and from the user's checkouts.
Each AI app has its own approvals. Nothing here sends anything over the network;
what a tool returns goes to the AI app that called it.
"""

from __future__ import annotations

import argparse
import fcntl
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from . import __version__
from . import incremental as _incremental
from .constants import server_icons
from .git_runner import run_git
from .graph import CorruptGraphDatabaseError, _sanitize_name
from .locking import WriteLock
from .private_files import may_show
from .registry import Registry

logger = logging.getLogger(__name__)

#: The AI apps a package is built for, and the name each is shown by.
CLIENTS = {
    "chatgpt": "ChatGPT",
    "claude": "Claude Code",
    "claude-desktop": "Claude",
    "grok-build": "Grok Build",
    "antigravity": "Antigravity",
    "deepseek-harness": "DeepSeek Harness",
}

INSTRUCTIONS = """\
Code Review Graph answers questions about code on this computer from an index of functions, \
classes, calls, imports and tests.

1. Call list_repositories first. If several repositories are listed and the user has not said \
which one they mean, ask them. Never guess.
2. If the one they want is not listed, call choose_repository. The user allows it in a window on \
their screen. Do not look for another way to read it.
3. Pass that repository_id to every other tool. Name the repository and commit in your answer.

search matches names, file paths and signatures, not meaning. Turn a question into likely English \
code words ("final report" -> "build report") whatever language the user writes in, and try \
other words before saying something is missing. Cite the path and line numbers a tool returned. If \
nothing matches, say so. Links are found by reading the code without running it, so an empty \
callers or tests list means "none found", not "none exist".
"""

_READ = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
_CHOOSE = {**_READ, "readOnlyHint": False, "idempotentHint": True}
_REMOVE = {**_CHOOSE, "destructiveHint": True}

#: How long a call waits for indexing before it answers "indexing". Several AI
#: apps give up on a tool call after 60 seconds.
_INDEX_WAIT_SECONDS = 25.0
_DIALOG_SECONDS = 240
_STOP_SECONDS = 10.0
_GIT_SECONDS = 30
#: The engine leaves out every file of a language whose grammar takes over five
#: seconds to load. The first start can be slower, as macOS checks new libraries.
_GRAMMAR_SECONDS = 60
_MAX_FETCH_LINES = 400
_MAX_FETCH_CHARS = 40_000
_MAX_FETCH_BYTES = 5 * 1024 * 1024
_MAX_DIFF_CHARS = 12_000

#: Engine fields that only make sense with the engine's own tool names, or that
#: are database row numbers.
_DROPPED_FIELDS = frozenset({
    "_hints", "_graph", "next_tool_suggestions", "context_savings", "parent_name",
    "entry_point_id", "path_ids", "created_at", "updated_at", "confidence_tier",
})
#: What a row's ID, ``path::symbol``, and its kind already say. A review can hold
#: a hundred rows, and an AI app cuts off an answer that is too long.
_IN_THE_ID = ("file_path", "name", "language", "is_test")
#: Fields that hold file text, which is returned as written.
_TEXT_FIELDS = frozenset({"source", "diff"})

_CONFIRM_SCRIPT = """\
on run argv
  tell current application to activate
  set answer to display dialog (item 1 of argv) with title "Code Review Graph" ¬
    buttons {"Don't Allow", "Allow"} default button "Don't Allow" ¬
    cancel button "Don't Allow" with icon caution giving up after (item 2 of argv as integer)
  if gave up of answer then error "timed out" number -1712
  return "allowed"
end run
"""
_PICK_SCRIPT = """\
on run argv
  tell current application to activate
  return POSIX path of (choose folder with prompt (item 1 of argv))
end run
"""


class _HiddenError(Exception):
    """A row names a file whose contents and name are kept back, such as ``.env``."""


class _IndexingError(Exception):
    """The index is still being built, so the call has no answer yet."""


# ---------------------------------------------------------------------------
# What the user allowed
# ---------------------------------------------------------------------------


def default_state_dir(client: str) -> Path:
    """Where one AI app's approvals and graphs live."""
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".local" / "share"
    return base / "code-review-graph-plugin" / client


def _repository_id(root: Path) -> str:
    """A stable ID that names the folder without giving away where it is."""
    name = re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")[:40] or "repository"
    return f"{name}-{hashlib.sha256(os.fsencode(root)).hexdigest()[:8]}"


def _display_path(root: Path) -> str:
    """*root* with the home folder, and so the account name, written as ``~``."""
    try:
        return f"~/{root.relative_to(Path.home().resolve()).as_posix()}"
    except ValueError:
        return root.as_posix()


class Approvals:
    """The repositories the user allowed one AI app to read."""

    def __init__(self, state: Path) -> None:
        self.state = state
        self.graphs = state / "graphs"
        self.graphs.mkdir(parents=True, exist_ok=True)
        os.chmod(state, 0o700)

    @contextmanager
    def _writing(self) -> Iterator[Registry]:
        # Each chat may have its own server process, all sharing this folder.
        with open(self.state / "registry.lock", "w", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield Registry(self.state / "registry.json")

    @contextmanager
    def _reading(self) -> Iterator[dict[str, Path]]:
        with open(self.state / "registry.lock", "a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            yield {
                entry["alias"]: Path(entry["path"])
                for entry in Registry(self.state / "registry.json").list_repos()
                if isinstance(entry, dict) and entry.get("alias") and entry.get("path")
            }

    def all(self) -> dict[str, Path]:
        """Approved repositories by ID. Read on every call, so removal is immediate."""
        with self._reading() as approved:
            return approved

    @contextmanager
    def folder(self, repository_id: str, root: Path) -> Iterator[Path]:
        """The graph folder, made if missing. No chat can remove the approval meanwhile."""
        with self._reading() as approved:
            if approved.get(repository_id) != root:
                raise _not_available()
            data_dir = self.graphs / repository_id
            data_dir.mkdir(parents=True, exist_ok=True)
            yield data_dir

    def add(self, root: Path) -> str:
        repository_id = _repository_id(root)
        data_dir = self.graphs / repository_id
        with self._writing() as registry:
            data_dir.mkdir(parents=True, exist_ok=True)
            registry.register(str(root), alias=repository_id, data_dir=str(data_dir))
        return repository_id

    def withdraw(self, repository_id: str) -> None:
        """End the approval. The graph is still there: see :meth:`Indexer.remove`."""
        with self._writing() as registry:
            registry.unregister(repository_id)

    def delete_withdrawn_graph(self, repository_id: str) -> None:
        """Delete a graph, unless the user has allowed its repository again."""
        with self._writing() as registry:
            if registry.find_by_alias(repository_id) is None:
                shutil.rmtree(self.graphs / repository_id, ignore_errors=True)


def _not_available() -> ToolError:
    return ToolError(
        "That repository is not available. Call list_repositories for the ones the "
        "user allowed, or choose_repository so they can allow another."
    )


def repository_top(path: str | Path) -> Path:
    """The top folder of the Git checkout that holds *path*, or a ``ToolError``."""
    from .tools._common import _validate_repo_root

    folder = Path(path).expanduser()
    if not folder.is_absolute():
        raise ToolError("Pass the full path of the folder, or no path to let the user pick one.")
    try:
        folder = folder.resolve()
        if not folder.is_dir():
            raise ToolError(f"There is no folder at {_sanitize_name(str(path))}.")
        found = run_git(
            ["rev-parse", "--show-toplevel"], cwd=folder, capture_output=True,
            timeout=_GIT_SECONDS, check=False,
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise ToolError(f"That folder could not be opened: {_reason(exc)}") from None
    if found.returncode != 0:
        raise ToolError(_git_problem(found.stderr))
    try:
        # The engine's own rules: never the home folder or anything above it.
        return _validate_repo_root(os.fsdecode(found.stdout.rstrip(b"\n")))
    except ValueError:
        raise ToolError(
            "That folder is too broad or is not a normal Git checkout. Choose the "
            "project's own folder."
        ) from None


def _git_problem(stderr: bytes) -> str:
    text = stderr.decode("utf-8", "replace")
    if "xcode" in text.lower() or "xcrun" in text.lower():
        return (
            "Git is not installed. Ask the user to open Terminal, run "
            "`xcode-select --install`, finish the installer, then try again."
        )
    if "dubious ownership" in text:
        return "Git refuses this folder because another user account owns it."
    if "Operation not permitted" in text or "Permission denied" in text:
        return _NO_ACCESS
    return "That folder is not inside a Git repository. Choose a folder that has one."


_NO_ACCESS = (
    "macOS blocked access to that folder. Ask the user to allow this app under System "
    "Settings > Privacy & Security > Files and Folders, then try again."
)


def _reason(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return _NO_ACCESS
    if isinstance(exc, FileNotFoundError) and exc.filename == "git":
        return "Git is not installed."
    if isinstance(exc, subprocess.TimeoutExpired):
        return "it took too long to answer."
    if isinstance(exc, OSError):
        return exc.strerror or "it is not readable."
    return "bad path." if isinstance(exc, ValueError) else "an unexpected error."


class Asker:
    """Asks the user, in a macOS window, which repository an AI app may read.

    The window belongs to this process. The model can cause it to appear, but
    only the person at the screen can answer it.
    """

    def __init__(self, client: str) -> None:
        self.app = CLIENTS.get(client, "Your AI app")
        self._one_at_a_time = threading.Lock()

    def _run(self, script: str, *args: str) -> str | None:
        if sys.platform != "darwin":
            raise ToolError("Choosing a repository from chat needs macOS.")
        if not self._one_at_a_time.acquire(blocking=False):
            raise ToolError("A window is already open. Ask the user to answer that one first.")
        try:
            # Values travel as arguments, never inside the script text.
            done = subprocess.run(
                ["/usr/bin/osascript", "-e", script, "--", *args],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=_DIALOG_SECONDS + 10,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None
        except OSError:
            raise ToolError("The approval window could not be opened.") from None
        finally:
            self._one_at_a_time.release()
        if done.returncode == 0:
            return os.fsdecode(done.stdout.rstrip(b"\n"))
        error = done.stderr.decode("utf-8", "replace")
        if "-128" in error or "-1712" in error:  # "Don't Allow" or Cancel, or no answer
            return None
        logger.warning("The approval window failed: %s", error.strip())
        raise ToolError(
            "The approval window could not be shown. The user must be signed in at this "
            "Mac's screen to choose a repository."
        )

    def pick(self) -> Path | None:
        """The folder the user picked, or None if they closed the window."""
        picked = self._run(_PICK_SCRIPT, f"Choose the repository {self.app} may read.")
        return Path(picked) if picked else None

    def confirm(self, root: Path) -> bool:
        message = (
            f"Let {self.app} read this repository?\n\n"
            f"{_sanitize_name(root.name)}\n{_sanitize_name(_display_path(root))}\n\n"
            "Code Review Graph indexes it on this Mac. Code that answers your questions is "
            f"shared with {self.app} as part of the chat."
        )
        return self._run(_CONFIRM_SCRIPT, message, str(_DIALOG_SECONDS)) == "allowed"


# ---------------------------------------------------------------------------
# Keeping each graph in step with the files on disk
# ---------------------------------------------------------------------------


def _git_text(root: Path, *args: str) -> str | None:
    result = run_git(args, cwd=root, capture_output=True, timeout=_GIT_SECONDS, check=False)
    return os.fsdecode(result.stdout.strip()) if result.returncode == 0 else None


def working_state(root: Path) -> dict[str, Any]:
    """The commit, the uncommitted files and a fingerprint of both."""
    commit = _git_text(root, "rev-parse", "--verify", "HEAD")
    listing = run_git(
        ["status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all"],
        cwd=root, capture_output=True, timeout=_GIT_SECONDS, check=False,
    )
    if listing.returncode != 0:
        raise ToolError(_git_problem(listing.stderr))
    digest = hashlib.sha256(f"{__version__}\0{commit}".encode())
    changed = []
    for entry in listing.stdout.split(b"\0"):
        if not entry:
            continue
        path = os.fsdecode(entry[3:])
        changed.append(path)
        digest.update(entry + b"\0")
        try:
            info = os.lstat(root / path)
            digest.update(f"{info.st_mode}.{info.st_size}.{info.st_mtime_ns}".encode())
        except OSError:
            digest.update(b"gone")
    return {
        "commit": commit,
        "branch": _git_text(root, "symbolic-ref", "--short", "-q", "HEAD"),
        "changed": changed,
        "fingerprint": digest.hexdigest(),
    }


def _is_damaged(exc: BaseException) -> bool:
    if isinstance(exc, CorruptGraphDatabaseError):
        return True
    code = getattr(exc, "sqlite_errorcode", None) or 0
    return code & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _drop_if_damaged(graph: Path) -> None:
    """Delete a graph SQLite cannot read. The engine updates a graph but never replaces one.

    Another chat may be building the same graph, so this looks for itself, under the
    lock that builds take, and leaves a sound graph alone.
    """
    lock = WriteLock(graph)
    lock.acquire(blocking=True)  # ``with lock`` would carry on without it.
    try:
        if not graph.exists():
            return
        try:
            with closing(sqlite3.connect(graph)) as database:
                sound = database.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        except sqlite3.DatabaseError as exc:
            if not _is_damaged(exc):
                raise
            sound = False
        if not sound:
            for name in (graph.name, f"{graph.name}-wal", f"{graph.name}-shm"):
                graph.with_name(name).unlink(missing_ok=True)
    finally:
        lock.release()


def build_index(root: Path, data_dir: Path) -> int:
    """Build or update one graph, then record what it was built from.

    Runs in its own process, so a parser crash cannot take the server down.
    """
    from .tools import build_or_update_graph

    before = working_state(root)  # A change made during the build must show as a new state.
    if not (data_dir / "index.json").exists():
        _drop_if_damaged(data_dir / "graph.db")
    try:
        result = build_or_update_graph(repo_root=str(root), wait_for_lock=True)
    except (CorruptGraphDatabaseError, sqlite3.DatabaseError) as exc:
        if not _is_damaged(exc):
            raise
        _drop_if_damaged(data_dir / "graph.db")
        result = build_or_update_graph(repo_root=str(root), wait_for_lock=True)
    ok = result.get("status") in ("ok", "partial")
    record = {
        "fingerprint": before["fingerprint"] if ok else None,
        "commit": before["commit"],
        "indexed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files_not_parsed": len(result.get("errors") or []),
    }
    if not ok:
        print(result.get("error") or result.get("summary"), file=sys.stderr)
    target = data_dir / "index.json"
    partial = data_dir / f"index.json.{os.getpid()}"
    partial.write_text(json.dumps(record), encoding="utf-8")
    os.replace(partial, target)
    return 0 if ok else 1


def _kill_job(pid: int) -> None:
    """End an index process and its parser processes. Its graph is deleted next."""
    # macOS answers PermissionError for a process that has just ended.
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


@contextmanager
def _running_job(data_dir: Path) -> Iterator[bool]:
    """Hold ``index.lock``, with this process's ID in it, while it builds the graph.

    Yields False if the folder was deleted.
    """
    try:
        handle = open(data_dir / "index.lock", "a+", encoding="utf-8")
    except FileNotFoundError:
        yield False
        return
    with handle:
        fcntl.lockf(handle, fcntl.LOCK_EX)  # Unlike flock, not shared with a forked parser.
        handle.truncate(0)
        handle.write(str(os.getpid()))
        handle.flush()
        try:
            yield True
        finally:
            handle.truncate(0)


def _stop_other_job(data_dir: Path) -> None:
    """End a build of this graph that another chat's server started."""
    try:
        handle = open(data_dir / "index.lock", "r+", encoding="utf-8")
    except FileNotFoundError:
        return  # Nothing was started, or it has yet to check the approval.
    with handle:
        deadline = time.monotonic() + _STOP_SECONDS
        while time.monotonic() < deadline:
            try:
                fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except (BlockingIOError, PermissionError):  # POSIX allows either.
                handle.seek(0)
                pid = handle.read()
            # The lock is held, so this is the process that holds it.
            if pid.isdigit():
                _kill_job(int(pid))
            time.sleep(0.05)
    # Without its approval the graph is never read, and it is deleted all the same.
    logger.warning("An index job did not stop within %d seconds.", _STOP_SECONDS)


class Indexer:
    """Starts index builds and says whether a graph matches the files on disk."""

    def __init__(self, approvals: Approvals, wait: float = _INDEX_WAIT_SECONDS) -> None:
        self._approvals = approvals
        self._wait = wait
        self._jobs: dict[str, subprocess.Popen[bytes]] = {}
        self._lock = threading.Lock()

    def record(self, repository_id: str) -> dict[str, Any]:
        try:
            path = self._approvals.graphs / repository_id / "index.json"
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def distrust(self, repository_id: str) -> None:
        """Have the next question check the graph and rebuild it if it is damaged."""
        (self._approvals.graphs / repository_id / "index.json").unlink(missing_ok=True)

    def current(self, repository_id: str, state: dict[str, Any]) -> bool:
        return (
            self.record(repository_id).get("fingerprint") == state["fingerprint"]
            and (self._approvals.graphs / repository_id / "graph.db").exists()
        )

    def _start(self, repository_id: str, root: Path) -> subprocess.Popen[bytes]:
        command = [sys.executable, "-P", "-s"]
        if sys.pycache_prefix:
            command += ["-X", f"pycache_prefix={sys.pycache_prefix}"]
        command += ["-m", __name__ if __name__ != "__main__" else "code_review_graph.plugin_server"]
        command += ["--state", str(self._approvals.state), "--index", str(root)]
        with (
            self._approvals.folder(repository_id, root) as data_dir,
            open(data_dir / "index.log", "wb") as log,
        ):
            return subprocess.Popen(
                command, cwd=data_dir, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True,  # So that _kill_job also ends its parser processes.
            )

    def remove(self, repository_id: str) -> None:
        """End an approval, stop the build it allowed and delete the graph.

        In that order: a build started by any chat checks the approval first, so none
        can start after this one was stopped, and nothing writes the folder again.
        """
        self._approvals.withdraw(repository_id)
        with self._lock:
            job = self._jobs.pop(repository_id, None)
        if job is not None and job.poll() is None:
            _kill_job(job.pid)
            job.wait()
        _stop_other_job(self._approvals.graphs / repository_id)
        self._approvals.delete_withdrawn_graph(repository_id)

    def busy(self, repository_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(repository_id)
        return job is not None and job.poll() is None

    def ready(self, repository_id: str, root: Path) -> dict[str, Any]:
        """Bring the graph up to date and return what it was built from."""
        state = working_state(root)
        deadline = time.monotonic() + self._wait
        for _attempt in range(3):  # Files can keep changing while they are indexed.
            if self.current(repository_id, state):
                break
            with self._lock:
                job = self._jobs.get(repository_id)
                if job is None or job.poll() is not None:
                    job = self._jobs[repository_id] = self._start(repository_id, root)
            try:
                code = job.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                raise _IndexingError from None
            if code != 0:
                if self._approvals.all().get(repository_id) != root:
                    raise _not_available()  # Removing it is what stopped the job.
                raise ToolError(self._failure(repository_id))
            state = working_state(root)
        return state

    def _failure(self, repository_id: str) -> str:
        """The last line of the build log, without paths."""
        try:
            log = (self._approvals.graphs / repository_id / "index.log").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            log = ""
        lines = [line.strip() for line in log.splitlines() if line.strip()]
        detail = _sanitize_name(re.sub(r"(/[^\s:'\"]+)+", "<path>", lines[-1])) if lines else ""
        return (
            "Indexing this repository failed, so there is no answer from it. "
            f"{detail} Try again once. If it fails again, tell the user."
        ).replace("  ", " ")


# ---------------------------------------------------------------------------
# What a tool may return
# ---------------------------------------------------------------------------


def _clean(value: Any, prefix: str, field: str = "") -> Any:
    """Engine output with repo-relative paths and without private files.

    The engine returns absolute paths, which would tell the AI provider the
    user's account name and folder layout. A row about a file that usually holds
    secrets is left out whole.
    """
    if isinstance(value, str):
        if field in _TEXT_FIELDS:
            return value
        if value.startswith(prefix) and not may_show(value[len(prefix):].split("::", 1)[0]):
            raise _HiddenError
        return value.replace(prefix, "")
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if key in _DROPPED_FIELDS or (key == "id" and isinstance(item, int)):
                continue
            cleaned["id" if key == "qualified_name" else key] = _clean(item, prefix, key)
        path = cleaned.get("file_path")
        if path and str(cleaned.get("id", "")).split("::", 1)[0] == path:
            for key in _IN_THE_ID:
                cleaned.pop(key, None)
        return cleaned
    if isinstance(value, (list, tuple)):
        kept = []
        for item in value:
            try:
                kept.append(_clean(item, prefix, field))
            except _HiddenError:
                continue
        return kept
    return value


def _read_source(root: Path, name: str, first: int, last: int | None) -> dict[str, Any]:
    """Lines *first* to *last* of an indexed file that belongs to the repository."""
    from .tools._common import _get_store
    from .tools.review import _snippet_files

    unavailable = ToolError("That file is not part of the index. Pass an id or path from search.")
    if not may_show(name):
        raise unavailable
    store, root = _get_store(str(root))
    try:
        if not _snippet_files(store, root, [name]):
            raise unavailable
    finally:
        store.close()
    try:
        # Open the file the name leads to, if that one may be shown too, and refuse
        # if it became a link since.
        real = (root / name).resolve()
        if not may_show(real.relative_to(root).as_posix()):
            raise unavailable
        descriptor = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_FETCH_BYTES:
                raise ToolError("That file is too large to return.")
            data = handle.read(_MAX_FETCH_BYTES)
    except (OSError, ValueError):
        raise unavailable from None
    lines = data.decode("utf-8", "replace").split("\n")
    if lines and not lines[-1]:
        lines.pop()
    wanted = len(lines) if last is None else min(last, len(lines))
    end = min(wanted, first + _MAX_FETCH_LINES - 1)
    text = "\n".join(lines[first - 1:end])
    if len(text) > _MAX_FETCH_CHARS:
        text = text[:_MAX_FETCH_CHARS].rsplit("\n", 1)[0]
        end = first + text.count("\n")
    answer: dict[str, Any] = {
        "path": name, "line_start": first, "line_end": end, "total_lines": len(lines),
        "source": text,
    }
    if end < wanted:
        answer["next_line"] = end + 1
    return answer


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


def create_server(
    client: str,
    state: Path,
    *,
    asker: Asker | None = None,
    index_wait: float = _INDEX_WAIT_SECONDS,
    version: str = __version__,
) -> FastMCP:
    """The plugin's MCP server. *asker* and *index_wait* are replaced in tests."""
    os.environ["CRG_HOME"] = str(state)
    approvals = Approvals(state)
    indexer = Indexer(approvals, index_wait)
    ask = asker or Asker(client)
    server: FastMCP = FastMCP(
        "code-review-graph", instructions=INSTRUCTIONS, version=version, icons=server_icons()
    )

    def allowed(repository_id: str) -> Path:
        root = approvals.all().get(repository_id)
        if root is None:
            raise _not_available()
        try:
            # A folder replaced by a link since the approval is a different folder.
            if root.resolve() != root or not (root / ".git").exists():
                raise FileNotFoundError(root)
        except PermissionError:
            raise ToolError(_NO_ACCESS) from None
        except OSError:
            raise ToolError(
                "That repository was moved or deleted. Ask the user to choose it again "
                "with choose_repository."
            ) from None
        # The engine would look the folder up, and use the user's checkout if it was
        # not found, such as when another chat removes the repository meanwhile.
        _incremental.use_data_dir(root, approvals.graphs / repository_id)
        return root

    def check_not_removed(repository_id: str, root: Path) -> None:
        """Refuse an answer if a chat removed the repository while it was being made."""
        if approvals.all().get(repository_id) != root:
            # Opening the graph may have made its folder again.
            approvals.delete_withdrawn_graph(repository_id)
            raise _not_available()

    def about(repository_id: str, root: Path, state: dict[str, Any]) -> dict[str, Any]:
        record = indexer.record(repository_id)
        details: dict[str, Any] = {
            "repository_id": repository_id,
            "name": _sanitize_name(root.name),
            "commit": state["commit"],
            "branch": state["branch"],
            "uncommitted_files": len(state["changed"]),
            "indexed_at": record.get("indexed_at"),
        }
        if record.get("files_not_parsed"):
            details["files_not_parsed"] = record["files_not_parsed"]
        return details

    def answers(work: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        """Run *work* on an allowed, up-to-date repository and clean what it returns."""

        @functools.wraps(work)
        def call(repository_id: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
            root = allowed(repository_id)
            try:
                state = indexer.ready(repository_id, root)
                try:
                    result = work(root, *args, **kwargs)
                except (CorruptGraphDatabaseError, sqlite3.DatabaseError) as exc:
                    if not _is_damaged(exc):
                        raise
                    indexer.distrust(repository_id)
                    state = indexer.ready(repository_id, root)
                    result = work(root, *args, **kwargs)
                body = _clean(result, root.as_posix().rstrip("/") + "/")
            except _IndexingError:
                return {
                    "status": "indexing",
                    "repository_id": repository_id,
                    "next_step": "Indexing is still running. Call this tool again to keep waiting.",
                }
            except _HiddenError:
                raise ToolError("That file is kept private.") from None
            except ToolError:
                raise
            except Exception as exc:
                # Engine errors quote absolute paths, so they stay in the log.
                logger.exception("%s failed", work.__name__)
                raise ToolError(f"The question could not be answered: {_reason(exc)}") from None
            finally:
                check_not_removed(repository_id, root)
            return {"repository": about(repository_id, root, state), **body}

        # FastMCP reads the schema from the signature, where *work* takes the root.
        del call.__wrapped__  # type: ignore[attr-defined]
        call.__annotations__ = {**work.__annotations__, "repository_id": str}
        call.__annotations__.pop("root", None)
        call.__signature__ = _public_signature(work)  # type: ignore[attr-defined]
        return call

    @server.tool(title="List repositories", annotations=_READ)
    def list_repositories() -> dict[str, Any]:
        """List the repositories the user allowed, with their index status. Call this first."""
        rows = []
        for repository_id, root in sorted(approvals.all().items()):
            row: dict[str, Any] = {
                "repository_id": repository_id,
                "name": _sanitize_name(root.name),
                "folder": _sanitize_name(_display_path(root)),
            }
            try:
                current = working_state(allowed(repository_id))
            except ToolError as exc:
                rows.append({**row, "status": "unavailable", "problem": str(exc)})
                continue
            except (OSError, subprocess.SubprocessError) as exc:
                rows.append({**row, "status": "unavailable", "problem": _reason(exc)})
                continue
            row.update(about(repository_id, root, current))
            matches = indexer.current(repository_id, current)
            building = indexer.busy(repository_id)
            row["status"] = "indexing" if building else "ready" if matches else "needs_update"
            rows.append(row)
        if not rows:
            step = "Call choose_repository so the user can pick a repository."
        elif all(row["status"] == "unavailable" for row in rows):
            step = "Tell the user about the problem. No question can be answered until it is fixed."
        elif len(rows) == 1:
            step = "Pass this repository_id to search. It is updated automatically."
        else:
            step = "If the user has not said which repository they mean, ask them."
        return {"repositories": rows, "next_step": step}

    @server.tool(title="Choose a repository", annotations=_CHOOSE)
    def choose_repository(path: str | None = None) -> dict[str, Any]:
        """Ask the user to allow a repository, then index it.

        Opens a window on the user's screen: a folder picker, or, if you pass the full path of
        a folder the user named, a yes/no question about it. Tell the user to look for it.
        """
        if path is None:
            picked = ask.pick()
            if picked is None:
                return {"status": "cancelled", "next_step": "The user did not pick a folder."}
            root = repository_top(picked)
            # Picking the folder is the approval, unless the repository is wider than it.
            agreed = root == picked.resolve() or ask.confirm(root)
        else:
            root = repository_top(path)
            agreed = approvals.all().get(_repository_id(root)) == root or ask.confirm(root)
        if not agreed:
            return {
                "status": "not_allowed",
                "next_step": "The user did not allow this repository. Do not ask again "
                "unless they want to.",
            }
        repository_id = approvals.add(root)
        try:
            state = indexer.ready(repository_id, root)
        except _IndexingError:
            return {
                "status": "indexing",
                "repository_id": repository_id,
                "next_step": "The user allowed it. Indexing is running; call graph_status.",
            }
        return {
            "status": "ready",
            "repository": about(repository_id, root, state),
            "next_step": "Pass this repository_id to search.",
        }

    @server.tool(title="Remove a repository", annotations=_REMOVE)
    def remove_repository(repository_id: str) -> dict[str, Any]:
        """Stop reading a repository and delete its index. The user's own files are not touched."""
        if repository_id not in approvals.all():
            raise _not_available()
        indexer.remove(repository_id)
        return {"status": "removed", "repository_id": repository_id}

    @server.tool(title="Check index status", annotations=_READ)
    @answers
    def graph_status(root: Path) -> dict[str, Any]:
        """Bring one repository's index up to date and describe it."""
        from .tools import list_graph_stats

        stats = list_graph_stats(repo_root=str(root))
        wanted = ("files_count", "total_nodes", "total_edges", "languages", "nodes_by_kind")
        return {"status": "ready", **{key: stats[key] for key in wanted if key in stats}}

    @server.tool(title="Search code", annotations=_READ)
    @answers
    def search(root: Path, query: str, kind: str | None = None, limit: int = 8) -> dict[str, Any]:
        """Find functions, classes, tests and files, with their source and line numbers.

        Use identifiers or a few likely English code words, not a sentence. kind can be File,
        Class, Function, Type or Test.
        """
        from .tools import semantic_search_nodes

        if not query.strip() or len(query) > 500 or not 1 <= limit <= 25:
            raise ToolError("Pass a query of 1 to 500 characters and a limit of 1 to 25.")
        found = semantic_search_nodes(
            query, kind=kind, limit=limit, repo_root=str(root), include_source=True,
            max_source_lines=25,
        )
        fields = ("qualified_name", "name", "kind", "line_start", "line_end", "source")
        hits = [
            {"path": row["file_path"], **{key: row[key] for key in fields if key in row}}
            for row in found["results"]
        ]
        answer = {"query": query, "results": hits, "more": found.get("results_omitted", 0)}
        if not hits:
            answer["next_step"] = (
                "No indexed name, path or signature matches. Try other code words. If none "
                "match, tell the user it was not found."
            )
        return answer

    @server.tool(title="Read source", annotations=_READ)
    @answers
    def fetch(
        root: Path, id: str, line_start: int | None = None, line_end: int | None = None
    ) -> dict[str, Any]:
        """Read the current source of a result. Pass its id, or a file path from a result.

        Lines are the symbol's own unless you pass line_start and line_end.
        """
        from .tools._common import _get_store

        name = id.split("::", 1)[0]
        if "::" in id and line_start is None and line_end is None:
            store, _ = _get_store(str(root))
            try:
                node = store.get_node(f"{root.as_posix()}/{id}")
            finally:
                store.close()
            if node is None:
                raise ToolError("That id is not in the index. Pass an id from search unchanged.")
            if name.endswith(".ipynb"):
                raise ToolError("Notebook cells have no file lines. Fetch the notebook's path.")
            line_start, line_end = node.line_start, node.line_end
        first = 1 if line_start is None else line_start
        if first < 1 or (line_end is not None and line_end < first):
            raise ToolError("Pass line numbers from 1, with line_end not before line_start.")
        return {"id": id, **_read_source(root, name, first, line_end)}

    def symbol(root: Path, id: str) -> str:
        return f"{root.as_posix()}/{id}" if "::" in id or (root / id).is_file() else id

    @server.tool(title="Find related code", annotations=_READ)
    @answers
    def relationships(
        root: Path,
        id: str,
        relation: Literal[
            "callers_of", "callees_of", "references_to", "imports_of", "importers_of",
            "tests_for", "children_of", "inheritors_of",
        ],
        limit: int = 25,
    ) -> dict[str, Any]:
        """Find what calls, uses, imports, tests or extends a symbol. Pass an id from search."""
        from .tools import query_graph

        if not 1 <= limit <= 100:
            raise ToolError("Pass a limit of 1 to 100.")
        found = query_graph(relation, symbol(root, id), repo_root=str(root), max_results=limit)
        found.pop("edges", None)
        return found

    @server.tool(title="Trace a path between symbols", annotations=_READ)
    @answers
    def trace_path(root: Path, from_id: str, to_id: str) -> dict[str, Any]:
        """Find how one symbol reaches another through calls and imports."""
        from .tools import query_graph

        return query_graph(
            "path_to", symbol(root, from_id), repo_root=str(root), to=symbol(root, to_id)
        )

    @server.tool(title="Estimate change impact", annotations=_READ)
    @answers
    def change_impact(root: Path, files: list[str], max_depth: int = 2) -> dict[str, Any]:
        """Find the code and tests that depend on the given files. Paths are repo-relative."""
        from .tools import get_impact_radius

        if not 1 <= len(files) <= 50 or not 1 <= max_depth <= 4:
            raise ToolError("Pass 1 to 50 files and a max_depth of 1 to 4.")
        if not all(may_show(name) for name in files):
            raise ToolError("Pass paths relative to the repository, as search returns them.")
        found = get_impact_radius(files, max_depth=max_depth, max_results=25, repo_root=str(root))
        found.pop("edges", None)
        return found

    @server.tool(title="Review changes", annotations=_READ)
    @answers
    def review_diff(root: Path, base: str | None = None) -> dict[str, Any]:
        """Review a change: the diff, what it affects, and changed code with no linked test.

        Compares the files on disk with base, a branch or commit. Without base it covers the
        uncommitted changes, or the latest commit when there are none.
        """
        from .tools import detect_changes_func

        chosen = base or ("HEAD" if working_state(root)["changed"] else "HEAD~1")
        if chosen.startswith("-") or not re.fullmatch(r"[\w./~^@{}-]{1,200}", chosen):
            raise ToolError("Pass base as a branch name or a commit.")
        result = detect_changes_func(chosen, repo_root=str(root), max_results=20, max_flows=8)
        for key in ("changed_yaml_paths", "changed_json_paths"):  # The diff shows these.
            result[key] = result.get(key, [])[:5]
        names = [name for name in result.get("changed_files", []) if may_show(name)]
        if "changed_files" in result:
            result["changed_files"] = names
        if names:
            diff = run_git(
                ["--literal-pathspecs", "diff", "--no-color", chosen, "--", *names],
                cwd=root, capture_output=True, timeout=_GIT_SECONDS, check=False,
            ).stdout.decode("utf-8", "replace")
            result["diff"] = diff[:_MAX_DIFF_CHARS]
            result["diff_truncated"] = len(diff) > _MAX_DIFF_CHARS
        return {"compared_with": chosen, **result}

    @server.tool(title="Describe the architecture", annotations=_READ)
    @answers
    def architecture_overview(root: Path) -> dict[str, Any]:
        """Summarise a repository: its size, its groups of related code and its main flows."""
        from .tools import get_architecture_overview_func, list_flows, list_graph_stats

        stats = list_graph_stats(repo_root=str(root))
        overview = get_architecture_overview_func(repo_root=str(root), max_results=25)
        flows = list_flows(repo_root=str(root), limit=15)
        return {
            "files": stats.get("files_count"),
            "languages": stats.get("languages"),
            "groups": overview.get("communities", [])[:25],
            "links_between_groups": overview.get("cross_community_edges", []),
            "warnings": overview.get("warnings", []),
            "flows": [
                {key: flow.get(key) for key in ("name", "node_count", "file_count", "criticality")}
                for flow in flows.get("flows", [])
            ],
        }

    @server.tool(title="Read an execution flow", annotations=_READ)
    @answers
    def get_flow(root: Path, name: str) -> dict[str, Any]:
        """List the steps of a flow named by architecture_overview."""
        from .tools import get_flow as engine_get_flow

        return engine_get_flow(flow_name=name, repo_root=str(root), max_steps=40)

    return server


def _public_signature(work: Callable[..., Any]) -> Any:
    """*work*'s signature with ``repository_id`` in place of the repository's folder."""
    import inspect

    own = inspect.signature(work, eval_str=True)
    first = inspect.Parameter(
        "repository_id", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=str
    )
    return own.replace(parameters=[first, *list(own.parameters.values())[1:]])


def _clear_environment() -> None:
    """Drop settings meant for the user's own crg, Git and Python.

    An app started from a terminal passes its environment on. A ``GIT_DIR`` would
    point every query at another repository, and ``CRG_*`` could turn on cloud
    embeddings or symlink following.
    """
    for name in list(os.environ):
        if name.startswith(("CRG_", "GIT_", "PYTHON")):
            del os.environ[name]
    os.environ["PYTHONNOUSERSITE"] = "1"
    if sys.pycache_prefix:
        os.environ["PYTHONPYCACHEPREFIX"] = sys.pycache_prefix


def main(argv: list[str] | None = None) -> int:
    """Serve over stdio, or build one index when started by the server itself."""
    parser = argparse.ArgumentParser(prog="code-review-graph-plugin", description=__doc__)
    parser.add_argument("--client", choices=sorted(CLIENTS), default="claude")
    parser.add_argument("--state", type=Path, help="folder for approvals and graphs")
    parser.add_argument(
        "--approve", metavar="PATH", help="allow a repository without a window, then exit"
    )
    parser.add_argument("--index", metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument("--plugin-version", default=__version__, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    _clear_environment()
    state = (args.state or default_state_dir(args.client)).expanduser().resolve()
    os.environ["CRG_HOME"] = str(state)
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

    if args.index:
        root = Path(args.index)
        approvals = Approvals(state)
        repository_id = _repository_id(root)
        data_dir = approvals.graphs / repository_id
        os.environ["CRG_PARSER_LOAD_TIMEOUT_SECONDS"] = str(_GRAMMAR_SECONDS)
        _incremental.use_data_dir(root, data_dir)
        with _running_job(data_dir) as started:
            # Checked once the lock is held, so that Indexer.remove either finds
            # this process or has ended the approval already.
            if started and approvals.all().get(repository_id) == root:
                return build_index(root, data_dir)
        print("This repository is not allowed.", file=sys.stderr)
        return 1
    if args.approve:
        try:
            print(Approvals(state).add(repository_top(Path(args.approve).absolute())))
        except ToolError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        return 0

    # Stdout carries the protocol, so the engine must not print to it or fork.
    _incremental._MCP_STDIO_ACTIVE = True
    server = create_server(args.client, state, version=args.plugin_version)
    server.run(transport="stdio", show_banner=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
