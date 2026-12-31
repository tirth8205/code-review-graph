"""Keep the files crg writes in its data folder from following a link.

The default data folder, ``<repo>/.code-review-graph``, sits in the checkout,
so a clone can bring it, or bring files in it. A link there would send crg's
writes to the file it points at: the write lock is cut to nothing and a PID
written in, and SQLite writes a graph into an empty file. So:

* :func:`check_default_data_dir` refuses a default folder that is a link, or
  that holds files Git tracks (only ``languages.toml`` may be committed).
  Names are matched in any case, as macOS and Windows match them.
* :func:`check_legacy_database` does the same for the old
  ``.code-review-graph.db``, which crg moves into the data folder.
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

# Settings that add pathspec magic to every git command.
_PATHSPEC_ENV = frozenset({
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
})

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


def refuse_snapshot_data_dir(path: Path) -> None:
    """Never aim a worktree writer or its registry entry at snapshot state."""
    for folder in (path, *path.parents):
        if (folder.name.casefold() == "snapshots"
                and folder.parent.name.casefold() == ".code-review-graph"):
            raise DataFolderError(f"{path} is reserved for Git snapshots; use --snapshot instead")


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


def _tracked_as(repo_root: Path, path: Path) -> list[str]:
    """Paths Git tracks at *path*, or in it, with the name in any case.

    macOS and Windows file systems ignore case, so a committed
    ``.Code-Review-Graph/write.lock`` lands in ``.code-review-graph``. The
    name is matched without case for that reason.

    Empty when Git tracks none, or when Git cannot say (no checkout, no
    ``git``): the checks on each file still hold then.
    """
    if not os.path.lexists(path):
        return []
    index = _git_index(repo_root)
    if index is None:
        return []
    try:
        info = os.stat(index)
    except OSError:
        return []  # no index yet, so nothing is tracked
    key = (os.fspath(path), os.fspath(index), info.st_ino, info.st_size, info.st_mtime_ns)
    with _cache_lock:
        if key in _tracked:
            return _tracked[key]
    tracked = _tracked_in_index(repo_root, path, snapshot=False)
    if tracked is None:
        return []
    with _cache_lock:
        if len(_tracked) > 256:
            _tracked.clear()
        _tracked[key] = tracked
    return tracked


def _tracked_in_index(repo_root: Path, path: Path, *, snapshot: bool) -> list[str] | None:
    # Snapshots must check the checkout's own index even inside a Git hook.
    # Ordinary builds honor index overrides but not pathspec magic.
    env = {
        name: value for name, value in os.environ.items()
        if name not in _PATHSPEC_ENV and not (snapshot and name.upper().startswith("GIT_"))
    }
    try:
        result = run_git(
            ["ls-files", "-z", "--", f":(literal,icase){path.name}"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("git ls-files failed for %s: %s", path, exc)
        return None
    if result.returncode != 0:
        return None
    wanted = path.name.casefold()
    return [
        name for name in result.stdout.decode("utf-8", "surrogateescape").split("\0")
        if name and name.split("/", 1)[0].casefold() == wanted
    ]


def _shown(paths: list[str]) -> str:
    return ", ".join(paths[:3]) + (", ..." if len(paths) > 3 else "")


def check_default_data_dir(
    repo_root: Path, data_dir: Path, *, snapshot: bool = False,
) -> None:
    """Refuse links and checkout content. Snapshots require a verified, local index."""
    if is_link(data_dir):
        alternative = "" if snapshot else ", or set CRG_DATA_DIR to another folder"
        raise DataFolderError(
            f"{data_dir} is a link, so code-review-graph will not use it. "
            f"Remove the link{alternative}."
        )
    allowed = {f"{data_dir.name}/{name}".casefold() for name in _MAY_BE_TRACKED}
    if snapshot:
        tracked_paths = _tracked_in_index(repo_root, data_dir, snapshot=True)
        if tracked_paths is None:
            raise DataFolderError(f"Git could not verify the snapshot data folder {data_dir}")
    else:
        tracked_paths = _tracked_as(repo_root, data_dir)
    tracked = [name for name in tracked_paths if name.casefold() not in allowed]
    if tracked:
        alternative = "" if snapshot else ", or set CRG_DATA_DIR to another folder"
        raise DataFolderError(
            f"Git tracks files in {data_dir} ({_shown(tracked)}), so they came with the "
            "checkout and code-review-graph will not use the folder. Remove them "
            f"with `git rm` (only languages.toml belongs in Git there){alternative}."
        )


def check_legacy_database(repo_root: Path, legacy_db: Path) -> None:
    """Refuse the old ``<repo>/.code-review-graph.db`` when it is a link or Git tracks it.

    crg moves that file into the data folder and opens it as the graph, so
    one that came with the checkout must not be used.

    Raises:
        DataFolderError: *legacy_db* is a link, or Git tracks it.
    """
    if is_link(legacy_db):
        raise DataFolderError(
            f"{legacy_db} is a link, so code-review-graph will not use it as the graph."
        )
    tracked = _tracked_as(repo_root, legacy_db)
    if tracked:
        raise DataFolderError(
            f"Git tracks {_shown(tracked)}, so it came with the checkout and "
            "code-review-graph will not use it as the graph."
        )
