"""Notes that an update stood down, so the edit it was for is not lost.

A hook or watcher that finds the write lock held stands down (see
:mod:`code_review_graph.locking`). That is right when the running update will
read the edited file anyway, but the running update may have read that file
before the edit was saved. Without a record of the skip, the edit reached the
graph only when something else happened to run the next update.

So a run that stands down leaves a *pending note* in the data directory,
naming the files it was for, or saying "rescan" when it does not know. The
run that holds the lock reads the notes before it lets go, runs one more
incremental pass for them, and loops a bounded number of times. After it lets
go it looks once more, because a note can land between its last look and the
release. Notes still waiting after the last pass go to one update started in
the background (:func:`start_background_update`): a hook or an MCP call
returns at once, so no one would see a warning about them.

How the notes are kept, and why:

* **One file per note.** ``pending-update.<pid>.<random>.json`` next to
  ``graph.db``. No two writers ever touch the same file, so writing one needs
  no lock of its own and works the same on Windows, where a file another
  process has open cannot be replaced or deleted. Several notes are merged
  when they are read, which is what turns a burst of skipped hooks into one
  extra pass.
* **A note is deleted only after its pass finished.** A process killed in
  the middle leaves its notes behind, and the next update picks them up.
* **A note that cannot be read means "rescan".** A note cut short by a crash
  or a full disk, or one this release does not understand, asks for the
  widest pass rather than none.
* **At most 100 notes.** A run that finds that many writes its own note as a
  rescan, then deletes the others. Its note is newer than all of them, so the
  pass that reads it covers their edits too.
* **A note older than an hour, or dated in the future, reads as a rescan.**
  An update that reads every file covers it, whatever it named, so the next
  one drops it without an extra pass.
* **Two readers are harmless.** On Windows the write lock is not enforced, so
  two updates can read the same note. Both then do the same pass, and the
  second delete finds nothing to delete.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

logger = logging.getLogger(__name__)

#: Every note's file name starts with this, so a reader can find them all.
PENDING_PREFIX = "pending-update."
PENDING_SUFFIX = ".json"

#: Format version written into each note.
PENDING_FORMAT = 1

#: Extra passes one lock holder runs before it hands the rest to an update in
#: the background. Each pass can take as long as the edits behind it, and a
#: busy agent can keep writing notes for as long as passes keep running.
MAX_PENDING_PASSES = 3

# A note naming more files than this asks for a rescan instead: a pass that
# reads every file costs about the same and the note stays small.
_MAX_FILES_PER_NOTE = 500
# The same limit over every note read at once.
_MAX_FILES_PER_PASS = 2000
# Notes kept at once before a new one folds them into a single rescan.
_MAX_NOTES = 100
# Seconds after which a note reads as a rescan.
_MAX_NOTE_AGE = 3600.0
# A note larger than this is not one this module wrote.
_MAX_NOTE_BYTES = 1 << 20
# Paths longer than this are not real.
_MAX_PATH_CHARS = 4096


def is_pending_note(path: str | os.PathLike[str]) -> bool:
    """True when *path* names a pending note, judged by its file name."""
    name = os.path.basename(os.fsdecode(path))
    return name.startswith(PENDING_PREFIX) and name.endswith(PENDING_SUFFIX)


@dataclass(frozen=True)
class PendingBatch:
    """The notes read at one time, merged into one pass.

    ``rescan`` is True when any note asked for one or could not be read; the
    file list is then of no use, because a rescan reads every file.
    """

    notes: tuple[Path, ...]
    rescan: bool
    files: tuple[str, ...]


def _safe_relative(path: str) -> str | None:
    """*path* as a clean repository-relative POSIX path, or None.

    Anything that is not plainly a path inside the repository (absolute, a
    drive or share, a ``..`` step, a NUL, a backslash, text that is not UTF-8)
    is refused, and the caller asks for a rescan instead of guessing. On macOS
    and Linux a backslash is part of a file name, but graph paths read it as a
    folder break, so ``src\\a.py`` would be stored as ``src/a.py``.
    """
    if not isinstance(path, str) or not path or len(path) > _MAX_PATH_CHARS:
        return None
    if "\x00" in path or "\\" in path:
        return None
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate: it would fail later, in every update.
        return None
    if PureWindowsPath(path).drive or PureWindowsPath(path).root:
        return None
    posix = PurePosixPath(path)
    if posix.is_absolute() or any(part == ".." for part in posix.parts):
        return None
    parts = [part for part in posix.parts if part not in ("", ".")]
    if not parts:
        return None
    return "/".join(parts)


def _inside(path: Path, roots: list[Path]) -> str | None:
    """*path* relative to the first of *roots* that holds it, or None."""
    for root in roots:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            continue
    return None


def relative_files(repo_root: Path, files: Iterable[str] | None) -> list[str] | None:
    """Turn the paths a caller changed into repository-relative ones.

    Returns None, meaning "rescan", when there are no paths, too many, or any
    path that is not inside *repo_root*: a note must never name a file the
    reader would look for in the wrong place.
    """
    if files is None:
        return None
    roots = [Path(os.path.abspath(repo_root))]
    try:
        roots.append(repo_root.resolve())
    except (OSError, RuntimeError):
        pass
    relative: list[str] = []
    for raw in files:
        if not isinstance(raw, str) or not raw:
            return None
        candidate = Path(raw)
        if candidate.is_absolute():
            inside = _inside(candidate, roots)
            if inside is None:
                try:
                    inside = _inside(candidate.resolve(), roots)
                except (OSError, RuntimeError):
                    return None
            if inside is None:
                return None
            raw = inside
        clean = _safe_relative(raw.replace(os.sep, "/"))
        if clean is None:
            return None
        relative.append(clean)
    relative = list(dict.fromkeys(relative))
    if not relative or len(relative) > _MAX_FILES_PER_NOTE:
        return None
    return relative


def record_pending_update(db_path: Path, files: list[str] | None = None) -> Path | None:
    """Leave a note that an update stood down. Returns the note, or None.

    *files* are repository-relative paths (see :func:`relative_files`); None
    asks for a rescan. Never raises: a note that cannot be written is logged,
    and the caller stands down as it did before notes existed.
    """
    # Listed before this note is written, so this note is newer than every
    # note it may fold away below.
    waiting = pending_notes(db_path)
    fold = len(waiting) >= _MAX_NOTES
    clean = None
    if files is not None and not fold:
        clean = [path for path in (_safe_relative(f) for f in files) if path]
        if len(clean) != len(files) or not clean or len(clean) > _MAX_FILES_PER_NOTE:
            clean = None
    payload: dict[str, Any] = {
        "version": PENDING_FORMAT,
        "rescan": clean is None,
        "files": clean or [],
        "pid": os.getpid(),
        "created": time.time(),
    }
    data = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    directory = db_path.parent
    name = f"{PENDING_PREFIX}{os.getpid()}.{secrets.token_hex(8)}{PENDING_SUFFIX}"
    note = directory / name
    # O_EXCL: a fresh name, never someone else's note. A note cut short by a
    # crash or a full disk reads as a rescan, so no rename and no fsync are
    # needed to keep it safe.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(note, flags, 0o600)
    except OSError as exc:
        logger.warning("Cannot leave a pending-update note in %s: %s", directory, exc)
        return None
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    except OSError as exc:
        # The empty or partial file stays: it reads as a rescan, which is
        # still the note this run meant to leave.
        logger.warning("Cannot finish the pending-update note %s: %s", note, exc)
    finally:
        try:
            os.close(fd)
        except OSError:  # pragma: no cover - close of a local file
            pass
    if fold:
        # This note asks for a rescan, which covers every edit they were for.
        clear_pending_notes(waiting)
    return note


def _is_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file()
    except OSError:
        return False


def pending_notes(db_path: Path, skip: Collection[str] = frozenset()) -> list[Path]:
    """The notes waiting now, apart from those named in *skip*.

    Only regular files count: anything else with a note's name (a folder, a
    broken link) could never be read or deleted, and would keep a holder
    looking for ever.
    """
    directory = db_path.parent
    try:
        with os.scandir(directory) as entries:
            names = sorted(
                entry.name for entry in entries
                if is_pending_note(entry.name) and entry.name not in skip and _is_file(entry)
            )
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("Cannot list pending-update notes in %s: %s", directory, exc)
        return []
    return [directory / name for name in names]


def _read_note(note: Path) -> list[str] | None:
    """The files one note names, or None for a rescan (or an unreadable note).

    Raises FileNotFoundError for a note that is gone: someone else read it.
    """
    try:
        with open(note, "rb") as handle:
            raw = handle.read(_MAX_NOTE_BYTES + 1)
    except FileNotFoundError:
        raise
    except OSError as exc:
        logger.debug("Cannot read pending-update note %s: %s", note, exc)
        return None
    if len(raw) > _MAX_NOTE_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        # RecursionError: deeply nested JSON. A repository can ship a file
        # with a note's name, so this must not stop every update.
        return None
    if not isinstance(payload, dict) or payload.get("rescan") is not False:
        return None
    created = payload.get("created")
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        return None
    try:
        age = time.time() - created
    except OverflowError:
        return None
    # False for NaN too. A note from the future cannot be dated.
    if not 0 <= age <= _MAX_NOTE_AGE:
        return None
    files = payload.get("files")
    if not isinstance(files, list) or not files or len(files) > _MAX_FILES_PER_NOTE:
        return None
    clean = [_safe_relative(path) for path in files]
    if any(path is None for path in clean):
        return None
    return [path for path in clean if path is not None]


def asks_for_rescan(note: Path) -> bool:
    """True when *note* asks for a rescan, or cannot be read and so counts as one."""
    try:
        return _read_note(note) is None
    except FileNotFoundError:
        return False


def read_pending_updates(db_path: Path, skip: Collection[str] = frozenset()) -> PendingBatch | None:
    """Merge every waiting note into one batch, or None when there are none."""
    notes = pending_notes(db_path, skip)
    if not notes:
        return None
    rescan = False
    read: list[Path] = []
    files: dict[str, None] = {}
    for note in notes:
        try:
            named = _read_note(note)
        except FileNotFoundError:
            # Gone since the listing: another update read it first (Windows),
            # or a new note folded it away.
            continue
        read.append(note)
        if named is None:
            rescan = True
            continue
        files.update(dict.fromkeys(named))
    if not read:
        return None
    if len(files) > _MAX_FILES_PER_PASS:
        rescan = True
    return PendingBatch(
        notes=tuple(read),
        rescan=rescan,
        files=() if rescan else tuple(files),
    )


def clear_pending_notes(notes: Iterable[Path]) -> set[str]:
    """Delete *notes*. Returns the names dealt with, deleted or not.

    A note that cannot be deleted (on Windows, while another process still has
    it open) is left for the next update, which does its pass again. That
    repeat is harmless; losing the note would not be. The caller adds the
    names to its skip set so it does not run the same pass twice itself.
    """
    handled: set[str] = set()
    for note in notes:
        handled.add(note.name)
        try:
            os.unlink(note)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.debug("Cannot delete pending-update note %s: %s", note, exc)
    return handled


def start_background_update(repo_root: Path) -> subprocess.Popen[bytes] | None:
    """Start one ``update`` in the background for notes a run had to leave.

    It takes the lock like any other run: if another run holds it by then, it
    leaves a note for that run. Returns the process, or None when it could not
    be started (logged).
    """
    from .constants import python_cli_args

    command = [
        sys.executable, *python_cli_args(),
        "update", "--repo", str(repo_root), "--skip-flows", "--quiet",
    ]
    # Git's variables from a hook (a temporary index, say) are stale by the
    # time this runs.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    detach: dict[str, Any]
    if sys.platform == "win32":
        detach = {
            "creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        }
    else:
        detach = {"start_new_session": True}
    try:
        return subprocess.Popen(
            command, cwd=repo_root, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach,
        )
    except OSError as exc:
        logger.warning("Cannot start a background update for %s: %s", repo_root, exc)
        return None


class PendingDrain:
    """Runs the passes that waiting notes ask for, for one lock holder.

    Call :meth:`run` while holding the write lock and :meth:`after_release`
    once it is let go. *run_pass* does one incremental pass for a batch and
    returns True when the pass finished; a pass that did not finish keeps its
    notes for the next update. Notes still waiting once the bound is reached
    go to an update in the background.
    """

    def __init__(self, db_path: Path, repo_root: Path, max_passes: int | None = None) -> None:
        self.db_path = db_path
        self.repo_root = repo_root
        self.max_passes = MAX_PENDING_PASSES if max_passes is None else max_passes
        self.passes = 0
        self.handled: set[str] = set()
        # True when a pass did not finish: its notes wait for the next update.
        self.left = False
        # True when the bound was reached and an update in the background
        # took the rest.
        self.handed_off = False

    def covered(self, notes: Iterable[Path]) -> None:
        """Drop notes that a run has already answered.

        A rescan note written before a run that reads every file started is
        for an edit saved before that run read anything, so the run itself was
        the pass it asked for. A watch batch answers the notes its own watcher
        left for it.
        """
        self.handled |= clear_pending_notes(notes)

    def run(self, run_pass: Callable[[PendingBatch], bool]) -> None:
        """Run passes until no notes are waiting, the bound is reached, or one fails."""
        while not self.left and self.passes < self.max_passes:
            batch = read_pending_updates(self.db_path, self.handled)
            if batch is None:
                return
            self.passes += 1
            if not run_pass(batch):
                self.left = True
                return
            self.handled |= clear_pending_notes(batch.notes)

    def after_release(self, lock: Any, run_pass: Callable[[PendingBatch], bool]) -> None:
        """Pick up notes that landed while the lock was being let go.

        A run that stood down writes its note and then tries the lock once
        more, so a note that lands after this holder's last look is found
        either by that retry or here. When the lock is taken again by someone
        else, the new holder reads the note itself. Once the bound is reached,
        an update in the background takes what is left, as a hook or an MCP
        call has no one to tell.
        """
        while (
            not self.left
            and self.passes < self.max_passes
            and pending_notes(self.db_path, self.handled)
        ):
            if not lock.acquire():
                return
            try:
                self.run(run_pass)
            finally:
                lock.release()
        if not self.left and pending_notes(self.db_path, self.handled):
            logger.info(
                "Pending update notes are left after %d extra pass(es); "
                "starting an update in the background", self.passes,
            )
            if start_background_update(self.repo_root) is not None:
                self.handed_off = True
            else:
                self.left = True
