"""Keep the files crg writes in its data folder from following a link.

The default data folder, ``<repo>/.code-review-graph``, sits in the checkout,
so a clone can bring it, or bring files in it. A link there would send crg's
writes to the file it points at: the write lock is cut to nothing and a PID
written in, and SQLite writes a graph into an empty file. So:

* :func:`check_default_data_dir` refuses a default folder that is a link, or
  that holds files Git tracks (only ``languages.toml`` may be committed).
* :func:`open_no_follow` opens a file only if it is a plain file, never
  through a link.
* :func:`refuse_linked_database` refuses a ``graph.db`` or SQLite side file
  that is a link, before SQLite opens it.

A folder the user chose (``--data-dir`` or ``CRG_DATA_DIR``) may itself be a
link, but the files crg writes in it may not.
"""

from __future__ import annotations

import errno
import logging
import os
import stat
import subprocess
import threading
from pathlib import Path

from .constants import GIT_TIMEOUT
from .errors import DataFolderError
from .git_runner import run_git

logger = logging.getLogger(__name__)

# Flags that exist on some platforms only; 0 leaves them out elsewhere.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)
_JUNCTION_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)

#: SQLite's side files, named after the database.
DATABASE_SIDE_FILES = ("-wal", "-shm", "-journal")

#: Files in the default data folder that a team may commit on purpose.
_MAY_BE_TRACKED = frozenset({"languages.toml"})

# ``git ls-files`` reads only the index, so its answer for a data folder is
# kept until the index file changes. The index path is asked for once.
_index_paths: dict[tuple[str, str, str], Path | None] = {}
_tracked: dict[tuple[str, str, int, int, int], list[str]] = {}
_cache_lock = threading.Lock()


def is_link(path: str | os.PathLike[str]) -> bool:
    """Whether *path* itself (not a folder above it) is a symlink or junction."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return getattr(info, "st_reparse_tag", 0) == _JUNCTION_TAG


def link_error(path: str | os.PathLike[str]) -> DataFolderError:
    """The error for a link where crg wants a plain file."""
    return DataFolderError(
        f"{os.fspath(path)} is a link, so code-review-graph will not use it. "
        "Remove the link and run the command again."
    )


def open_no_follow(path: str | os.PathLike[str], flags: int, mode: int = 0o666) -> int:
    """``os.open`` that never follows a link and opens only a plain file.

    Where the platform has ``O_NOFOLLOW`` the open itself refuses a link, so
    one made after the check is refused too. Windows has no such flag, so
    there the check before the open is what refuses it.

    Raises:
        DataFolderError: *path* is a link.
        OSError: *path* cannot be opened, or is not a plain file.
    """
    name = os.fspath(path)
    if is_link(name):
        raise link_error(name)
    try:
        fd = os.open(name, flags | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY, mode)
    except OSError as exc:
        if is_link(name):
            raise link_error(name) from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a plain file", name)
        if _O_NONBLOCK:
            # Only there so a FIFO cannot hang the open.
            os.set_blocking(fd, True)
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_no_follow(path: str | os.PathLike[str], data: str | bytes) -> None:
    """Write *data* to *path* as ``write_text``/``write_bytes`` would, never via a link."""
    fd = open_no_follow(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    if isinstance(data, bytes):
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)


def refuse_link(path: str | os.PathLike[str]) -> None:
    """Raise :class:`DataFolderError` when *path* is a link."""
    if is_link(path):
        raise link_error(path)


def refuse_linked_database(db_path: Path) -> None:
    """Refuse a ``graph.db``, or a SQLite side file of it, that is a link.

    SQLite follows a linked database: it writes a new graph into the file
    the link points at when that file is empty, and turns another program's
    database to WAL mode. So the check comes before SQLite opens anything.
    """
    refuse_link(db_path)
    for suffix in DATABASE_SIDE_FILES:
        refuse_link(db_path.with_name(db_path.name + suffix))


def _git_index(repo_root: Path) -> Path | None:
    """The index file Git reads for *repo_root*, or None outside a checkout."""
    key = (
        os.fspath(repo_root),
        os.environ.get("GIT_DIR", ""),
        os.environ.get("GIT_INDEX_FILE", ""),
    )
    with _cache_lock:
        if key in _index_paths:
            return _index_paths[key]
    try:
        result = run_git(
            ["rev-parse", "--git-path", "index"],
            cwd=repo_root, capture_output=True, text=True, timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git rev-parse failed for %s: %s", repo_root, exc)
        return None
    found = result.stdout.strip() if result.returncode == 0 else ""
    index = repo_root / found if found else None
    with _cache_lock:
        _index_paths[key] = index
    return index


def _tracked_in(repo_root: Path, data_dir: Path) -> list[str]:
    """Files Git tracks in *data_dir* that should not be there.

    Empty when Git tracks none, or when Git cannot say (no checkout, no
    ``git``): the checks on each file still hold then.
    """
    if not os.path.lexists(data_dir):
        return []
    index = _git_index(repo_root)
    if index is None:
        return []
    try:
        info = os.stat(index)
    except OSError:
        return []  # no index yet, so nothing is tracked
    key = (os.fspath(data_dir), os.fspath(index), info.st_ino, info.st_size, info.st_mtime_ns)
    with _cache_lock:
        if key in _tracked:
            return _tracked[key]
    try:
        result = run_git(
            ["--literal-pathspecs", "ls-files", "-z", "--", data_dir.name],
            cwd=repo_root,
            capture_output=True,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git ls-files failed for %s: %s", data_dir, exc)
        return []
    if result.returncode != 0:
        return []
    allowed = {f"{data_dir.name}/{name}" for name in _MAY_BE_TRACKED}
    tracked = [
        name for name in result.stdout.decode("utf-8", "surrogateescape").split("\0")
        if name and name not in allowed
    ]
    with _cache_lock:
        if len(_tracked) > 256:
            _tracked.clear()
        _tracked[key] = tracked
    return tracked


def check_default_data_dir(repo_root: Path, data_dir: Path) -> None:
    """Refuse the default data folder when it is a link or came with the checkout.

    Raises:
        DataFolderError: *data_dir* is a link, or Git tracks files in it.
    """
    if is_link(data_dir):
        raise DataFolderError(
            f"{data_dir} is a link, so code-review-graph will not use it. Remove "
            "the link, or set CRG_DATA_DIR to the folder you want the graph in."
        )
    tracked = _tracked_in(repo_root, data_dir)
    if tracked:
        shown = ", ".join(tracked[:3]) + (", ..." if len(tracked) > 3 else "")
        raise DataFolderError(
            f"Git tracks files in {data_dir} ({shown}), so they came with the "
            "checkout and code-review-graph will not use the folder. Remove them "
            "with `git rm` (only languages.toml belongs in Git there), or set "
            "CRG_DATA_DIR to another folder."
        )
