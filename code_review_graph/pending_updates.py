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
release.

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
* **Only the lock holder reads and deletes notes.** On Windows the write lock
  is not enforced, so two updates can read the same note. Both then do the
  same pass, and the second delete finds nothing to delete. That is harmless.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

logger = logging.getLogger(__name__)

#: Every note's file name starts with this, so a reader can find them all.
PENDING_PREFIX = "pending-update."
PENDING_SUFFIX = ".json"

#: Format version written into each note.
PENDING_FORMAT = 1

#: Extra passes one lock holder runs before it leaves the rest for the next
#: update. Each pass can take as long as the edits behind it, and a busy agent
#: can keep writing notes for as long as passes keep running.
MAX_PENDING_PASSES = 3

# A note naming more files than this asks for a rescan instead: a pass that
# reads every file costs about the same and the note stays small.
_MAX_FILES_PER_NOTE = 500
# The same limit over every note read at once.
_MAX_FILES_PER_PASS = 2000
# A note larger than this is not one this module wrote.
_MAX_NOTE_BYTES = 1 << 20
# Paths longer than this are not real.
_MAX_PATH_CHARS = 4096


def pending_dir(db_path: Path) -> Path:
    """The directory the notes for *db_path* live in: the data directory."""
    return db_path.parent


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
    drive or share, a ``..`` step, a NUL) is refused, and the caller asks for a
    rescan instead of guessing.
    """
    if not isinstance(path, str) or not path or len(path) > _MAX_PATH_CHARS:
        return None
    if "\x00" in path:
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
        resolved_root = repo_root.resolve()
    except (OSError, RuntimeError):
        resolved_root = None
    if resolved_root is not None and resolved_root not in roots:
        roots.append(resolved_root)
    relative: list[str] = []
    for raw in files:
        if not isinstance(raw, str) or not raw:
            return None
        candidate = Path(raw)
        if candidate.is_absolute():
            inside = None
            for root in roots:
                try:
                    inside = candidate.relative_to(root).as_posix()
                    break
                except ValueError:
                    continue
            if inside is None:
                try:
                    resolved = candidate.resolve()
                except (OSError, RuntimeError):
                    return None
                for root in roots:
                    try:
                        inside = resolved.relative_to(root).as_posix()
                        break
                    except ValueError:
                        continue
            if inside is None:
                return None
            raw = inside
        clean = _safe_relative(raw.replace(os.sep, "/") if os.sep != "/" else raw)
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
    clean = None
    if files is not None:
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
    directory = pending_dir(db_path)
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
    return note


def _is_file(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file()
    except OSError:
        return False


def _note_paths(db_path: Path, skip: frozenset[str] | set[str]) -> list[Path]:
    """The notes waiting now. Only regular files count: anything else with a
    note's name (a folder, a broken link) could never be read or deleted, and
    would keep a holder looking for ever."""
    directory = pending_dir(db_path)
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
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("rescan") is not False:
        return None
    files = payload.get("files")
    if not isinstance(files, list) or not files or len(files) > _MAX_FILES_PER_NOTE:
        return None
    clean = [_safe_relative(path) for path in files]
    if any(path is None for path in clean):
        return None
    return [path for path in clean if path is not None]


def list_pending_notes(db_path: Path, skip: frozenset[str] | set[str] = frozenset()) -> list[Path]:
    """Every note waiting now, apart from those named in *skip*."""
    return _note_paths(db_path, skip)


def asks_for_rescan(note: Path) -> bool:
    """True when *note* asks for a rescan, or cannot be read and so counts as one."""
    try:
        return _read_note(note) is None
    except FileNotFoundError:
        return False


def has_pending_updates(db_path: Path, skip: frozenset[str] | set[str] = frozenset()) -> bool:
    """True when a note is waiting that is not in *skip*."""
    return bool(_note_paths(db_path, skip))


def read_pending_updates(
    db_path: Path, skip: frozenset[str] | set[str] = frozenset(),
) -> PendingBatch | None:
    """Merge every waiting note into one batch, or None when there are none."""
    notes = _note_paths(db_path, skip)
    if not notes:
        return None
    rescan = False
    read: list[Path] = []
    files: dict[str, None] = {}
    for note in notes:
        try:
            named = _read_note(note)
        except FileNotFoundError:
            # Gone since the listing. Only possible without flock (Windows),
            # where another update can read and delete it first.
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


class PendingDrain:
    """Runs the passes that waiting notes ask for, for one lock holder.

    Call :meth:`run` while holding the write lock and :meth:`after_release`
    once it is let go. *run_pass* does one incremental pass for a batch and
    returns True when the pass finished; a pass that did not finish keeps its
    notes for the next update.
    """

    def __init__(self, db_path: Path, max_passes: int | None = None) -> None:
        self.db_path = db_path
        self.max_passes = MAX_PENDING_PASSES if max_passes is None else max_passes
        self.passes = 0
        self.handled: set[str] = set()
        # True when notes were left for the next update: the bound was reached
        # or a pass did not finish.
        self.left = False

    def covered(self, notes: Iterable[Path]) -> None:
        """Drop notes that a run has already answered.

        A rescan note written before a run that reads every file started is
        for an edit saved before that run read anything, so the run itself was
        the pass it asked for. A watch batch answers the notes its own watcher
        left for it.
        """
        self.handled |= clear_pending_notes(notes)

    def run(self, run_pass: Callable[[PendingBatch], bool]) -> None:
        """Run passes until no notes are waiting, or the bound is reached."""
        while True:
            batch = read_pending_updates(self.db_path, self.handled)
            if batch is None:
                return
            if self.passes >= self.max_passes:
                self.left = True
                logger.warning(
                    "%d pending update note(s) are left for the next update: "
                    "this run already did %d extra pass(es)",
                    len(batch.notes), self.passes,
                )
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
        else, the new holder reads the note itself.
        """
        while (
            not self.left
            and self.passes < self.max_passes
            and has_pending_updates(self.db_path, self.handled)
        ):
            if not lock.acquire():
                return
            try:
                self.run(run_pass)
            finally:
                lock.release()
        if self.passes >= self.max_passes and has_pending_updates(self.db_path, self.handled):
            self.left = True
