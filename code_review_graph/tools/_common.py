"""Shared utilities for tool sub-modules."""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from ..constants import crg_home
from ..git_runner import enclosing_bare_git_dir, run_git
from ..graph import GraphStore, _sanitize_name
from ..incremental import find_project_root, get_db_path
from ..parser import normalize_file_path

_PROVENANCE_READ_TIMEOUT_SECONDS = 0.05
_PROVENANCE_GIT_TIMEOUT_SECONDS = 1.0

logger = logging.getLogger(__name__)


def _error_response(
    message: str, status: str = "error", **extra: Any,
) -> dict[str, Any]:
    """Build a standardised error response dict."""
    return {"status": status, "error": message, "summary": message, **extra}


def _read_live_git_head(root: Path) -> str | None:
    """Return the checked-out commit without making provenance mandatory.

    ``head_matches_build`` deliberately compares commits only. It does not
    claim that staged, unstaged, or untracked files are represented by the
    graph, avoiding the misleading ``is_stale=False`` contract from #458.
    """
    if not (root / ".git").exists():
        return None
    try:
        result = run_git(
            ["rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(root),
            timeout=_PROVENANCE_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        logger.debug("Could not read live Git HEAD for graph provenance", exc_info=True)
        return None
    if result.returncode != 0:
        logger.debug("git rev-parse failed while reading graph provenance")
        return None
    head_sha = result.stdout.strip()
    return head_sha or None


def graph_provenance(repo_root: str | None = None) -> dict[str, Any] | None:
    """Return best-effort build metadata for one repository's graph.

    The metadata read is deliberately read-only. Missing, incomplete, or
    unreadable graph databases must never make the enclosing tool call fail.
    """
    try:
        root = _resolve_root(repo_root)
        db_path = get_db_path(root, read_only=True)
        if not db_path.exists():
            return None

        # ``as_uri`` escapes URI-significant path characters before the
        # read-only mode query is appended. It also handles Windows drives.
        database_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        # Provenance is optional and reads only three local metadata rows.
        # Allow a brief commit boundary, but never inherit sqlite3's 5-second
        # default wait when a build or migration holds an exclusive lock.
        connection = sqlite3.connect(
            database_uri,
            uri=True,
            timeout=_PROVENANCE_READ_TIMEOUT_SECONDS,
        )
        try:
            rows = dict(connection.execute(
                "SELECT key, value FROM metadata WHERE key IN "
                "('last_updated', 'git_branch', 'git_head_sha')"
            ).fetchall())
        finally:
            connection.close()

        provenance: dict[str, Any] = {}
        updated_at = rows.get("last_updated")
        if isinstance(updated_at, str) and updated_at:
            provenance["updated_at"] = updated_at
            try:
                built_at = datetime.fromisoformat(updated_at)
                # Match aware timestamps with an aware ``now`` in the same
                # timezone; None preserves the stored naive/local format.
                now = datetime.now(tz=built_at.tzinfo)
                provenance["age_seconds"] = max(
                    0, int((now - built_at).total_seconds()),
                )
            except (OverflowError, TypeError, ValueError):
                # A malformed timestamp only removes the derived age. The raw
                # timestamp and independently valid branch/SHA remain useful.
                pass

        head_sha = rows.get("git_head_sha")
        if isinstance(head_sha, str) and head_sha:
            provenance["built_at_sha"] = head_sha
        if provenance:
            branch = rows.get("git_branch")
            if isinstance(branch, str) and branch:
                provenance["built_on_branch"] = branch
            live_head_sha = _read_live_git_head(root)
            if live_head_sha:
                provenance["head_sha"] = live_head_sha
                if isinstance(head_sha, str) and head_sha:
                    provenance["head_matches_build"] = live_head_sha == head_sha
        return provenance or None
    except Exception:
        return None


def with_provenance(result: Any, repo_root: str | None = None) -> Any:
    """Attach a ``_graph`` envelope without changing existing fields."""
    if not isinstance(result, dict) or "_graph" in result:
        return result
    provenance = graph_provenance(repo_root)
    if provenance:
        result["_graph"] = provenance
    return result

# Common JS/TS builtin method names filtered from callers_of results.
# "Who calls .map()?" returns hundreds of hits and is never useful.
# These are kept in the graph (callees_of still shows them) but excluded
# when doing reverse call tracing to reduce noise.
_BUILTIN_CALL_NAMES: set[str] = {
    "map", "filter", "reduce", "reduceRight", "forEach", "find", "findIndex",
    "some", "every", "includes", "indexOf", "lastIndexOf",
    "push", "pop", "shift", "unshift", "splice", "slice",
    "concat", "join", "flat", "flatMap", "sort", "reverse", "fill",
    "keys", "values", "entries", "from", "isArray", "of", "at",
    "trim", "trimStart", "trimEnd", "split", "replace", "replaceAll",
    "match", "matchAll", "search", "substring", "substr",
    "toLowerCase", "toUpperCase", "startsWith", "endsWith",
    "padStart", "padEnd", "repeat", "charAt", "charCodeAt",
    "assign", "freeze", "defineProperty", "getOwnPropertyNames",
    "hasOwnProperty", "create", "is", "fromEntries",
    "log", "warn", "error", "info", "debug", "trace", "dir", "table",
    "time", "timeEnd", "assert", "clear", "count",
    "then", "catch", "finally", "resolve", "reject", "all", "allSettled", "race", "any",
    "parse", "stringify",
    "floor", "ceil", "round", "random", "max", "min", "abs", "pow", "sqrt",
    "addEventListener", "removeEventListener", "querySelector", "querySelectorAll",
    "getElementById", "createElement", "appendChild", "removeChild",
    "setAttribute", "getAttribute", "preventDefault", "stopPropagation",
    "setTimeout", "clearTimeout", "setInterval", "clearInterval",
    "toString", "valueOf", "toJSON", "toISOString",
    "getTime", "getFullYear", "now",
    "isNaN", "parseInt", "parseFloat", "toFixed",
    "encodeURIComponent", "decodeURIComponent",
    "call", "apply", "bind", "next",
    "emit", "on", "off", "once",
    "pipe", "write", "read", "end", "close", "destroy",
    "send", "status", "json", "redirect",
    "set", "get", "delete", "has",
    "findUnique", "findFirst", "findMany", "createMany",
    "update", "updateMany", "deleteMany", "upsert",
    "aggregate", "groupBy", "transaction",
    "describe", "it", "test", "expect", "beforeEach", "afterEach",
    "beforeAll", "afterAll", "mock", "spyOn",
    "require", "fetch",
}


#: Roots the person running crg named: ``serve --repo``, a CLI ``--repo`` or
#: the folder a CLI command ran in. Only these may be one of the broad folders
#: :func:`_broad_root_reason` names. A root that came in a tool call never is.
_trusted_roots: dict[str, int] = {}
_trusted_roots_lock = threading.Lock()


def _path_key(path: Path) -> str:
    """Compare paths the way the file system does: Windows ignores case."""
    return os.path.normcase(str(path))


def _stat(path: "Path | str") -> os.stat_result | None:
    try:
        return os.stat(path)
    except (OSError, ValueError):  # missing, unreadable, or a NUL in the name
        return None


def _same_file(a: os.stat_result | None, b: os.stat_result | None) -> bool:
    """``os.path.samestat``, but never for a file system with no file numbers.

    Some (FAT and exFAT on Windows) report 0 for every file, which would make
    every folder on the disk look like every other.
    """
    if a is None or b is None or not a.st_ino or not b.st_ino:
        return False
    return os.path.samestat(a, b)


def _same_folder(a: Path, a_stat: os.stat_result | None, b: Path) -> bool:
    """Whether *a* and *b* are one folder, however each is spelt.

    The spelling alone is not enough. A disk that ignores letter case, a macOS
    firmlink (``/System/Volumes/Data/Users``), a Windows admin share or a bind
    mount each give one folder several spellings that ``resolve()`` leaves
    as they are. The file system's own identity for the folder does not
    change, so compare that too.
    """
    if _path_key(a) == _path_key(b):
        return True
    return a_stat is not None and _same_file(a_stat, _stat(b))


def _home_folders() -> list[Path]:
    """The home folders of the account running crg, resolved.

    ``HOME`` (``USERPROFILE`` on Windows) comes first. Whatever started crg
    can change it, so the account's own home counts too: the one in the
    account database on POSIX, ``HOMEDRIVE`` plus ``HOMEPATH`` on Windows.
    """
    spellings: list[str] = []
    try:
        spellings.append(str(Path.home()))
    except (KeyError, OSError, RuntimeError):  # no HOME, or it cannot be read
        pass
    if os.name == "nt":
        drive = os.environ.get("HOMEDRIVE", "")
        rest = os.environ.get("HOMEPATH", "")
        if drive and rest:
            spellings.append(drive + rest)
    else:
        try:
            import pwd

            spellings.append(pwd.getpwuid(os.getuid()).pw_dir)
        except (AttributeError, ImportError, KeyError, OSError):  # no entry for this user id
            pass
    homes: list[Path] = []
    for spelling in spellings:
        if not spelling:
            continue
        try:
            home = Path(spelling).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if all(_path_key(home) != _path_key(seen) for seen in homes):
            homes.append(home)
    return homes


def _holds_home(resolved: Path, target: os.stat_result | None, home: Path) -> bool:
    """Whether *resolved* is a folder above *home*, however either is spelt.

    Besides each folder above home, this asks whether *resolved* plus the
    rest of home's path reaches home itself, which also catches a spelling
    with no matching parent, such as ``/System/Volumes/Data`` on macOS.
    """
    home_stat = _stat(home)
    for parent in home.parents:
        if _same_folder(resolved, target, parent):
            return True
        if target is None or home_stat is None:
            continue
        try:
            # lstat: a link named like home that points at it does not make
            # the folder holding the link a folder above home.
            below = os.lstat(resolved / home.relative_to(parent))
        except (OSError, ValueError):
            continue
        if _same_file(below, home_stat):
            return True
    return False


def _crg_state_folder() -> Path | None:
    try:
        return crg_home().resolve()
    except (KeyError, OSError, RuntimeError):
        return None


def _broad_root_reason(resolved: Path) -> str | None:
    """Why *resolved* is too broad to be a root a tool call names, if it is.

    The home folder holds keys and settings, not one project, and crg makes
    its own state folder there, which looks like a project marker. So the
    home folder, any folder above it and crg's state folder are never taken
    from a tool call, even when one holds a ``.git`` (a dotfiles repository).
    Each is matched by what it is on disk, not only by how it is spelt.
    """
    target = _stat(resolved)
    homes = _home_folders()
    for home in homes:
        if _same_folder(resolved, target, home):
            return "is your home folder"
    for home in homes:
        if _holds_home(resolved, target, home):
            return "holds your home folder"
    if _same_folder(resolved, target, Path(resolved.anchor)):
        return "is the top of the file system"
    state = _crg_state_folder()
    if state is not None and _same_folder(resolved, target, state):
        return "is code-review-graph's own state folder"
    return None


def _is_trusted_root(resolved: Path) -> bool:
    """Whether the person running crg named *resolved*, however it is spelt."""
    target = _stat(resolved)
    named = os.environ.get("CRG_REPO_ROOT", "").strip()
    if named:
        try:
            if _same_folder(resolved, target, Path(named).expanduser().resolve()):
                return True
        except (OSError, RuntimeError, ValueError):
            pass
    with _trusted_roots_lock:
        keys = list(_trusted_roots)
    return any(_same_folder(resolved, target, Path(key)) for key in keys)


def trust_repo_root(path: "Path | str | None") -> str | None:
    """Let *path* be served even if it is the home folder.

    Only for a root the person running crg named, never for one a tool call
    sent. Returns a token for :func:`release_repo_root`, or None for no path.
    """
    if not path:
        return None
    try:
        key = _path_key(Path(path).resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    with _trusted_roots_lock:
        _trusted_roots[key] = _trusted_roots.get(key, 0) + 1
    return key


def release_repo_root(token: str | None) -> None:
    """Undo one :func:`trust_repo_root`."""
    if token is None:
        return
    with _trusted_roots_lock:
        count = _trusted_roots.get(token, 0) - 1
        if count > 0:
            _trusted_roots[token] = count
        else:
            _trusted_roots.pop(token, None)


@contextmanager
def trusted_repo_root(path: "Path | str | None") -> Iterator[None]:
    """:func:`trust_repo_root` for the length of a ``with`` block."""
    token = trust_repo_root(path)
    try:
        yield
    finally:
        release_repo_root(token)


def _is_state_folder(marker: Path) -> bool:
    """Whether *marker* is crg's own state folder, however it is spelt."""
    state = _crg_state_folder()
    if state is None:
        return False
    try:
        resolved = marker.resolve()
    except (OSError, RuntimeError):
        return False
    return _same_folder(resolved, _stat(resolved), state)


def _validate_repo_root(path: "Path | str") -> Path:
    """Validate that a path is a plausible project root.

    Ensures the path is an existing directory that contains a ``.git``,
    ``.svn``, or ``.code-review-graph`` directory, preventing arbitrary
    file-system traversal via the ``repo_root`` parameter.

    Unless the person running crg named the root themselves (see
    :func:`trust_repo_root` and ``CRG_REPO_ROOT``), it may also not be the
    home folder, a folder above it or crg's state folder, and crg's state
    folder does not count as a ``.code-review-graph`` marker: crg makes
    ``~/.code-review-graph`` itself.

    A folder git would read as a bare repository, or one inside it, is
    refused too: a clone can commit a bare repository's files, and git would
    then take that folder's ``config`` as the repository's own.
    """
    resolved = Path(path).resolve()
    trusted = _is_trusted_root(resolved)
    if not trusted:
        reason = _broad_root_reason(resolved)
        if reason is not None:
            raise ValueError(
                f"repo_root {reason}, not a project root: {resolved}. Pass the "
                "project's own folder as repo_root. To serve this folder on "
                "purpose, start the server with --repo or set CRG_REPO_ROOT."
            )
    if not resolved.is_dir():
        raise ValueError(
            f"repo_root is not an existing directory: {resolved}"
        )
    marker = resolved / ".code-review-graph"
    has_vcs = (
        (resolved / ".git").exists()
        or (resolved / ".svn").exists()
        or (marker.exists() and (trusted or not _is_state_folder(marker)))
    )
    if not has_vcs and marker.exists():
        raise ValueError(
            f"repo_root holds only code-review-graph's own state folder, "
            f"so it is not a project root: {resolved}. Pass the project's own "
            "folder as repo_root. To serve this folder on purpose, start the "
            "server with --repo or set CRG_REPO_ROOT."
        )
    if not has_vcs:
        raise ValueError(
            f"repo_root does not look like a project root "
            f"(no .git, .svn, or .code-review-graph directory found): "
            f"{resolved}"
        )
    bare = enclosing_bare_git_dir(resolved)
    if bare is not None:
        raise ValueError(
            f"repo_root is inside a folder Git reads as a bare repository ({bare}); "
            "pass the folder of a checkout instead"
        )
    return resolved


def _resolve_root(repo_root: str | None = None) -> Path:
    """Resolve and validate the repository root without opening a store."""
    return _validate_repo_root(Path(repo_root)) if repo_root else find_project_root()


def _open_graph_store(db_path: Path, command: str):
    """Open the graph store, recovering from an unusable database file.

    A restored CI cache can hold a truncated or half-written ``graph.db``,
    and it can just as easily hold a valid SQLite file whose tables are the
    wrong shape. SQLite refuses either one and the command used to die with a
    traceback, which is why ``action.yml``'s ``update || build`` fallback
    could not recover: the full build failed for exactly the same reason.
    ``build`` rewrites the graph from scratch, so there the bad file is
    discarded and the build proceeds.

    Every other command re-raises, and ``main`` prints the one actionable
    line the error already carries. That is the whole difference between the
    two paths, and it is worth stating why the reporting is not duplicated
    here: a second message would compete with the first, and one of them
    would drift.

    ``build`` discards only what ``CorruptGraphDatabaseError`` names, and
    that class is deliberately narrow. A contended database, a read-only
    checkout, a foreign SQLite file and a graph from a newer release all
    reach ``main`` as themselves, because deleting any of those would destroy
    a graph, or data, that is not broken.
    """
    from ..graph import CorruptGraphDatabaseError, GraphStore, discard_corrupt_database

    try:
        return GraphStore(db_path)
    except CorruptGraphDatabaseError as exc:
        if command != "build":
            raise
        logger.warning(
            "Graph database at %s is unusable (%s); discarding it and "
            "building from scratch.",
            db_path, exc.reason,
        )
        discard_corrupt_database(db_path)
        return GraphStore(db_path)


def _get_store(
    repo_root: str | None = None,
    *,
    db_path: Path | None = None,
    recover_corrupt: bool = False,
) -> tuple[GraphStore, Path]:
    """Resolve repo root and open the graph store.

    Callers own the returned store and must close it (try/finally or
    context manager) to avoid leaking SQLite file descriptors.

    A graph built for another repository is refused here rather than
    answered from: every tool wraps its body in ``except Exception`` and
    reports ``{"status": "error"}``, so the caller is told which repository
    the graph belongs to instead of being served its symbols.
    """
    from ..incremental import assert_graph_serves_root

    root = _resolve_root(repo_root)
    if db_path is None:
        db_path = get_db_path(root)
    store = _open_graph_store(db_path, "build") if recover_corrupt else GraphStore(db_path)
    try:
        assert_graph_serves_root(root, store)
    except BaseException:
        store.close()
        raise
    return store, root


def _resolve_graph_file_paths(
    store: GraphStore, root: Path, file_paths: list[str],
) -> list[str]:
    """Compatibility wrapper returning only matched graph paths."""
    return _resolve_graph_file_paths_with_unmatched(store, root, file_paths)[0]


def _resolve_graph_file_paths_with_unmatched(
    store: GraphStore, root: Path, file_paths: list[str],
) -> tuple[list[str], list[str]]:
    """Resolve user-facing file paths to the paths stored in the graph.

    Graphs may contain absolute paths, repo-relative paths, or cwd-relative
    paths depending on how they were built. Tool inputs are usually relative to
    repo root, so exact matching alone can miss existing graph nodes.
    """
    resolved: list[str] = []
    unmatched: list[str] = []
    seen: set[str] = set()
    unmatched_seen: set[str] = set()

    def add(path: str) -> None:
        if path not in seen:
            resolved.append(path)
            seen.add(path)

    for file_path in file_paths:
        matched = False
        raw = file_path.replace("\\", "/")
        candidates = [raw]
        path = Path(file_path)
        if path.is_absolute():
            try:
                candidates.append(str(path.resolve().relative_to(root)).replace("\\", "/"))
            except ValueError:
                pass
        else:
            candidates.append(normalize_file_path(root / path))

        for candidate in candidates:
            if store.get_nodes_by_file(candidate):
                matched = True
                add(candidate)

        suffixes = []
        for candidate in candidates:
            normalized = candidate.replace("\\", "/")
            if normalized not in suffixes:
                suffixes.append(normalized)

        for suffix in suffixes:
            for matched_path in store.get_files_matching(suffix):
                matched = True
                add(matched_path)
        if not matched and file_path not in unmatched_seen:
            unmatched_seen.add(file_path)
            # Reported back to the client, and an auto-detected path comes
            # straight from the working tree, so it is untrusted text. It also
            # lands in a line of the summary, so it may not start a new line.
            unmatched.append(_sanitize_name(file_path).replace("\n", " "))

    return resolved, unmatched


def _unmatched_file_warning(unmatched: list[str]) -> str:
    """Explain incomplete path coverage without growing an unbounded summary."""
    if not unmatched:
        return ""
    paths = ", ".join(unmatched[:5])
    if len(unmatched) > 5:
        paths += f" (+{len(unmatched) - 5} more)"
    return f"  - {len(unmatched)} requested file(s) are not indexed: {paths}"


# ---------------------------------------------------------------------------
# Result bounding (#849 follow-up)
# ---------------------------------------------------------------------------
#
# Every MCP tool response has to survive a client-side context window. #849
# found get_affected_flows returning 247k tokens inside a workflow documented
# as "5 tool calls, 800 tokens total"; PR #853 capped that one tool. These
# helpers give the remaining tools the same contract:
#
#   * ``total`` always reports the untruncated count,
#   * ``truncated`` marks that the list was cut,
#   * the summary line says how many of how many are shown.
#
# Each tool pairs a caller-facing default with a hard ceiling. The ceiling
# exists so a caller passing ``max_results=1_000_000`` still gets a response
# that fits the ~25k-token budget most MCP clients allow for one tool result.


def _validate_positive_int(value: int, name: str) -> int:
    """Validate a caller-supplied result bound.

    Mirrors the check ``query.py`` applies to ``max_results``: ``bool`` is
    rejected explicitly because ``True`` would otherwise silently mean 1.
    """
    if isinstance(value, bool) or value < 1:
        raise ValueError(f"{name} must be an integer greater than or equal to 1")
    return value


def _bounded(
    items: "list[Any]", max_results: int, hard_cap: int,
) -> tuple[list[Any], int, bool]:
    """Cap *items* at ``min(max_results, hard_cap)``.

    Returns ``(visible, total, truncated)`` where ``total`` is the
    untruncated length, so callers can always report the real count.
    """
    total = len(items)
    limit = min(max_results, hard_cap)
    return list(items[:limit]), total, total > limit


def _shown_of(shown: int, total: int) -> str:
    """Return the ``", showing N of M"`` fragment used by capped summaries."""
    return f", showing {shown} of {total}" if shown < total else ""


def compact_response(
    summary: str,
    key_entities: list[str] | None = None,
    risk: str = "unknown",
    communities: list[str] | None = None,
    flows_affected: list[str] | None = None,
    next_tool_suggestions: list[str] | None = None,
    data: dict[str, Any] | None = None,
    detail_level: str = "minimal",
) -> dict[str, Any]:
    """Standard compact response format for token efficiency."""
    resp: dict[str, Any] = {
        "status": "ok",
        "summary": summary,
    }
    if key_entities:
        resp["key_entities"] = key_entities[:10]
    if risk != "unknown":
        resp["risk"] = risk
    if communities:
        resp["communities"] = communities[:5]
    if flows_affected:
        resp["flows_affected"] = flows_affected[:5]
    if next_tool_suggestions:
        resp["next_tool_suggestions"] = next_tool_suggestions[:3]
    if detail_level != "minimal" and data:
        resp["data"] = data
    return resp
