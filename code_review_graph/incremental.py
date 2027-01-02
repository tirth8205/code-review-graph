"""Incremental graph update logic.

Detects changed files via git diff, re-parses only changed + impacted files,
and updates the graph accordingly. Also supports CLI invocation for hooks.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import fnmatch
import hashlib
import json
import logging
import multiprocessing
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import Counter, deque
from contextlib import closing
from functools import partial
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Generator,
    Iterable,
    Iterator,
    NamedTuple,
    Optional,
)

from . import install_plan, js_config_scope, parser_epoch
from .build_state import advance_to_postprocess_pending
from .build_summary import (
    IGNORE_FILE_NAME,
    ParseProfile,
    count_no_parser,
    parse_clock,
    small_graph_size,
    summarize,
)
from .constants import GIT_TIMEOUT as _GIT_TIMEOUT
from .constants import (
    INTERFACE_KEY,
    discovery_timeout,
    env_float,
    env_int,
    normalize_file_path,
    read_only_requested,
)
from .csharp_resolver import restore_csharp_references
from .data_links import check_default_data_dir, check_legacy_database, open_no_follow
from .errors import (
    ChangeDiscoveryError,
    DataFolderError,
    GraphRootMismatchError,
    GraphStoreError,
)
from .git_runner import run_git
from .graph import GraphNode, GraphStore
from .locking import WriteLock, write_lock_path
from .pending_updates import (
    PendingBatch,
    PendingDrain,
    is_pending_note,
    record_pending_update,
)
from .watch_observer import make_observer

if TYPE_CHECKING:
    from .parser import CodeParser


def _get_code_parser_cls():
    cls = globals().get("CodeParser")
    if cls is None:
        from .parser import CodeParser

        globals()["CodeParser"] = CodeParser
        return CodeParser
    return cls


def __getattr__(name: str):
    if name == "CodeParser":
        from .parser import CodeParser
        globals()["CodeParser"] = CodeParser
        return CodeParser
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_MAX_PARSE_WORKERS = env_int("CRG_PARSE_WORKERS", min(os.cpu_count() or 4, 8))
# With fewer files than this, starting parse workers costs more than it saves.
_SERIAL_PARSE_BELOW = 8

# Set only while the in-process FastMCP server is using stdio transport.
# This is deliberately separate from ``sys.stdin.isatty()``: CI, cron, and
# redirected CLI builds also have non-TTY stdin, but do not share the MCP
# transport's file-descriptor lifetime problem.
_MCP_STDIO_ACTIVE = False

# Set only while the in-process FastMCP server is using the HTTP transport. Its
# requests run on other threads, so a build there must not change the working
# folder or environment of the whole process, which a process pool does (see
# ``_pool_workers_start_outside_repo``). It parses with threads instead.
_MCP_HTTP_ACTIVE = False

# Each process-pool worker runs this module in its own process, while each
# thread-pool worker needs isolated parser state.  A thread-local cache covers
# both cases and avoids rebuilding CodeParser (including its grammar probes and
# parser caches) for every file in a parallel build.
_PARSE_WORKER_STATE = threading.local()


def _windows_console_handle(fileno: int) -> bool:
    """Return True when ``fileno`` is a real Windows console.

    On Windows, ``isatty()`` is True for any character device, including the
    ``NUL`` device that ``subprocess`` uses for ``stdin=DEVNULL`` and that
    Node uses for ``stdio: "ignore"``. Only a console handle accepts
    ``GetConsoleMode``, so that call tells the two apart.
    """
    if sys.platform != "win32":
        return False
    # Any failure means "not shown to be a console", which picks threads: a
    # slower build at worst, never a crash. A Python built without ctypes, or
    # a handle too large for ctypes to pass as a C int, must not stop a build.
    try:
        import ctypes
        import msvcrt
    except ImportError:
        return False
    try:
        handle = msvcrt.get_osfhandle(fileno)
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
        return False


def _stdin_is_interactive() -> bool:
    """Return True only when stdin is an interactive terminal."""
    try:
        if not sys.stdin.isatty():
            return False
        if sys.platform == "win32":
            return _windows_console_handle(sys.stdin.fileno())
    except (AttributeError, OSError, ValueError):
        return False
    return True


def _select_executor_kind() -> str:
    """Return 'process' or 'thread' for parallel parsing.

    Defaults to ``process`` (the original behavior, fastest on Linux/macOS).
    Auto-switches to ``thread`` for an active MCP stdio server on every
    platform, where ``ProcessPoolExecutor`` workers can inherit the transport
    pipe/socket and prevent EOF shutdown, and for an MCP HTTP server, whose
    other requests must not see the working folder change while a process
    pool runs (see ``_pool_workers_start_outside_repo``). The older Windows
    non-TTY fallback remains for direct integrations that predate the
    explicit transport flag (issues #46, #136, PR #615). On Windows, stdin
    redirected from the ``NUL`` device counts as non-interactive even though
    ``isatty()`` is True for it, because a caller that kills such a run
    leaves its pool workers behind as orphans.

    Override explicitly with ``CRG_PARSE_EXECUTOR={process,thread}``.

    Tree-sitter parsing in the worker releases the GIL during native
    parsing, so the speedup loss for falling back to threads is small
    (typically <30% on the full-build path) and the trade is worth it
    to avoid the deadlock + zombie process accumulation.
    """
    explicit = os.environ.get("CRG_PARSE_EXECUTOR", "").strip().lower()
    if explicit in ("process", "thread"):
        return explicit
    if _MCP_STDIO_ACTIVE or _MCP_HTTP_ACTIVE:
        return "thread"
    if sys.platform == "win32" and not _stdin_is_interactive():
        return "thread"
    return "process"


# The working folder and PYTHONSAFEPATH are process-wide; one pool at a time.
_POOL_START_LOCK = threading.Lock()


def _new_interpreters_read_safe_path() -> bool:
    """Whether the Pythons multiprocessing starts leave their working folder off ``sys.path``.

    They do when ``PYTHONSAFEPATH`` is set, unless this process ignores the
    environment (``-E``); with ``-P`` or ``-I`` they are started with that flag.
    """
    return bool(sys.flags.safe_path) or not sys.flags.ignore_environment


def _interpreter_folder() -> str | None:
    """Return the running Python's own folder, which the parsed repository is not."""
    for candidate in (
        sys.prefix,
        sys.base_prefix,
        os.path.dirname(os.path.abspath(sys.executable)),
    ):
        if candidate and os.path.isdir(candidate):
            return candidate
    return None


@contextlib.contextmanager
def _working_folder_outside_repo() -> Iterator[bool]:
    """Work from a folder the repository is not, then go back; yield whether that worked.

    A new empty folder only this user can write to (a shared temporary folder
    would not do: anyone could add modules there). When none can be made, as
    on a read-only or full disk, the running Python's own folder.
    """
    try:
        private_dir: str | None = tempfile.mkdtemp(prefix="crg-parse-")
    except OSError as exc:
        logger.debug("No private folder to start workers in (%s)", exc)
        private_dir = None
    try:
        previous_cwd: str | None = os.getcwd()
    except OSError:
        previous_cwd = None
    moved = False
    try:
        for folder in (private_dir, _interpreter_folder()):
            if folder is None:
                continue
            try:
                os.chdir(folder)
            except OSError as exc:
                logger.debug("Could not work from %s: %s", folder, exc)
                continue
            moved = True
            break
        yield moved
    finally:
        if moved and previous_cwd is not None:
            try:
                os.chdir(previous_cwd)
            except OSError as exc:
                logger.warning(
                    "Could not return to %s after parsing: %s", previous_cwd, exc,
                )
        if private_dir is not None:
            shutil.rmtree(private_dir, ignore_errors=True)


@contextlib.contextmanager
def _pool_workers_start_outside_repo(start_method: str) -> Iterator[bool]:
    """Keep the interpreters a process pool starts from importing the repository's modules.

    Spawn and forkserver workers, and the helper processes multiprocessing
    starts with them, run ``python -c ...`` in this process's working folder,
    which is usually the repository being parsed. ``-c`` puts that folder first
    on ``sys.path``, so a ``multiprocessing/`` package in the repository would
    be imported in place of the standard library's. While the pool starts and
    runs, this sets ``PYTHONSAFEPATH``, which keeps that folder off
    ``sys.path``. Where it does not (``-E``), this process also works from
    another folder (see :func:`_working_folder_outside_repo`); workers take
    the folder from this process, and every path they are given is absolute.
    Both are put back afterwards. Fork workers start no interpreter, so
    nothing changes for them.

    Yields False when no other folder could be used, so the caller can parse
    with threads instead.
    """
    if start_method == "fork":
        yield True
        return
    with _POOL_START_LOCK:
        previous_safe_path = os.environ.get("PYTHONSAFEPATH")
        os.environ["PYTHONSAFEPATH"] = "1"
        try:
            if _new_interpreters_read_safe_path():
                yield True
            else:
                with _working_folder_outside_repo() as moved:
                    yield moved
        finally:
            if previous_safe_path is None:
                os.environ.pop("PYTHONSAFEPATH", None)
            else:
                os.environ["PYTHONSAFEPATH"] = previous_safe_path


@contextlib.contextmanager
def _parse_executor(max_workers: int) -> Iterator[concurrent.futures.Executor]:
    """Yield the parallel-parse executor selected by [_select_executor_kind]."""
    if _select_executor_kind() == "thread":
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as threads:
            yield threads
        return
    context = multiprocessing.get_context()
    with _pool_workers_start_outside_repo(context.get_start_method()) as ready:
        if not ready:
            logger.warning(
                "Parsing with threads: there is no folder outside the repository "
                "to start worker processes in.",
            )
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as threads:
                yield threads
            return
        with concurrent.futures.ProcessPoolExecutor(
            max_workers=max_workers, mp_context=context,
        ) as processes:
            yield processes


def start_resource_tracker_outside_repo() -> None:
    """Start multiprocessing's resource tracker so that it cannot import the repository's modules.

    On POSIX, under the spawn and forkserver start methods, the first lock or
    semaphore this process makes starts that helper as ``python -c ...`` in the
    working folder. tqdm makes one for each progress bar, as when a
    sentence-transformers model loads. Later locks reuse a running tracker, so
    starting it here first, through :func:`_pool_workers_start_outside_repo`,
    covers them. Does nothing on Windows and under fork, which start no tracker.
    """
    if os.name != "posix":
        return
    start_method = (
        multiprocessing.get_start_method(allow_none=True)
        or multiprocessing.get_all_start_methods()[0]
    )
    if start_method == "fork":
        return
    from multiprocessing import resource_tracker

    with _pool_workers_start_outside_repo(start_method) as ready:
        if not ready:
            return
        try:
            resource_tracker.ensure_running()
        except OSError as exc:
            logger.warning("Could not start the multiprocessing resource tracker: %s", exc)

logger = logging.getLogger(__name__)

# How many files a complete graph of this repository holds. Parseable files can
# yield no rows (generic YAML), so the inventory alone cannot say a graph is
# partial. Zero means nothing has confirmed it yet.
VERIFIED_FILE_COUNT_KEY = "verified_file_count"
CPP_IDENTITY_VERSION = "1"
_CPP_IDENTITY_METADATA_KEY = "cpp_identity_version"
# Namespace/call context, static and generic-arity evidence (5); attribute-marked
# tests such as xUnit [Fact] and MSTest [TestMethod] (#1226), and new T() calls
# (#1227) (6); ``?.`` calls and ``///`` summaries read by tree-sitter-c-sharp 0.25 (7).
CSHARP_IDENTITY_VERSION = "7"
_CSHARP_IDENTITY_METADATA_KEY = "csharp_identity_version"
_CSHARP_PENDING_METADATA_KEY = "csharp_identity_pending_files"
# Nested class members take the full scope chain (#934). A graph built before
# holds leaf-scoped identities for them, and an importer re-parsed with
# unchanged bytes keeps its node rows, so its new edges would name nodes that
# do not exist. Files with nested classes reparse once instead.
NESTED_SCOPE_IDENTITY_VERSION = "1"
_NESTED_SCOPE_METADATA_KEY = "nested_scope_identity_version"
_NESTED_SCOPE_PENDING_KEY = "nested_scope_identity_pending_files"
# Python, C++ and Julia keep their own nested spellings; Ruby already took the
# chain (#1087) and C# has its own gate above.
_NESTED_SCOPE_UNCHANGED_LANGUAGES = ("python", "cpp", "julia", "ruby", "csharp")
# Java records are classes (#1247). A graph built before holds a record's
# members under the file or the outer class, and the same reasoning applies:
# files that may declare a record reparse once, retried through the
# nested-scope pending list.
JAVA_RECORD_IDENTITY_VERSION = "1"
_JAVA_RECORD_METADATA_KEY = "java_record_identity_version"
_JAVA_RECORD_WORD_RE = re.compile(rb"\brecord\b")
_CPP_IDENTITY_PENDING_KEY = "cpp_identity_pending"
_DEPENDENTS_PENDING_KEY = "dependents_reparse_pending"
# Files an update dropped that may come back unchanged, which no diff against
# the last synced commit shows (#1371).
_REMOVED_FILES_KEY = "removed_files"
# Those of them that an ignore rule or a missing parser keeps out, and a hash of
# the rules that did. They are read again only when the rules change, so a big
# ignored folder does not slow every later update.
_KEPT_OUT_FILES_KEY = "removed_files_kept_out"
_KEPT_OUT_RULES_KEY = "removed_files_rules"
# An update reports a file like this as failed, so that it keeps its rows.
_GRAMMAR_NOT_LOADED = "its tree-sitter grammar could not be loaded"


def _grammar_failed(parser: Any, path: Path, source: bytes) -> bool:
    """Whether a grammar *parser*'s last parse of *path* needed did not load.

    Asked straight after that parse, in the process that ran it: a pool
    worker on spawn has its own probe results, and the parent never probes
    some grammars at all.
    """
    check = getattr(parser, "grammar_failed_to_load", None)
    return callable(check) and check(path, source) is True


def _load_pending_paths(store: GraphStore, key: str) -> set[str]:
    """Repo-relative paths a metadata *key* holds for the next update to retry."""
    try:
        files = json.loads(store.get_metadata(key) or "[]")
    except (TypeError, ValueError):
        return set()
    if not isinstance(files, list):
        return set()
    return {
        path for path in files
        if isinstance(path, str)
        and path
        and not Path(path).is_absolute()
        and ".." not in Path(path).parts
    }


def _nested_scope_files(store: GraphStore, repo_root: Path) -> set[str]:
    """Files whose nested class members held leaf-scoped identities before #934."""
    placeholders = ",".join("?" for _ in _NESTED_SCOPE_UNCHANGED_LANGUAGES)
    rows = store._conn.execute(
        "SELECT DISTINCT file_path FROM nodes WHERE kind = 'Class' "  # nosec B608
        f"AND parent_name IS NOT NULL AND language NOT IN ({placeholders})",
        _NESTED_SCOPE_UNCHANGED_LANGUAGES,
    )
    return {
        Path(row[0]).relative_to(repo_root).as_posix()
        for row in rows
        if Path(row[0]).is_relative_to(repo_root)
    }


def _java_record_files(store: GraphStore, repo_root: Path) -> set[str]:
    """Java files that may declare a record, which graphs before #1247 did not index.

    The stored rows cannot tell: a record with no methods left none. Any file
    holding the word ``record`` reparses once; a false match only costs a parse.
    """
    files: set[str] = set()
    for (file_path,) in store._conn.execute(
        "SELECT DISTINCT file_path FROM nodes WHERE language = 'java'",
    ):
        path = Path(file_path)
        if not path.is_relative_to(repo_root):
            continue
        try:
            if _JAVA_RECORD_WORD_RE.search(path.read_bytes()):
                files.add(path.relative_to(repo_root).as_posix())
        except OSError:
            continue  # Gone or unreadable: stale reconciliation handles it.
    return files


def _load_dependents_pending(store: GraphStore, repo_root: Path) -> set[str]:
    """Files to read again although nothing shows that they changed.

    Importers whose forced re-parse failed, and every file an update that
    stopped half way had to read. The new hash of the file that changed may be
    stored already, or its rows gone, so nothing else would find them.

    Only files the graph holds: a new file still shows as changed, and one that
    ``forget`` or an ignore rule took out must not come back.
    """
    return {
        path for path in _load_pending_paths(store, _DEPENDENTS_PENDING_KEY)
        if store.get_nodes_by_file(str(repo_root / path))
    }


def _load_cpp_identity_pending(store: GraphStore) -> set[str] | None:
    """Load failed paths from a complete attempt of this identity version.

    A missing/older checkpoint must still take the normal full migration path.
    Keep the global version stale until every recorded replacement succeeds.
    """
    try:
        state = json.loads(store.get_metadata(_CPP_IDENTITY_PENDING_KEY) or "null")
    except (TypeError, ValueError):
        return None
    if not isinstance(state, dict) or state.get("version") != CPP_IDENTITY_VERSION:
        return None
    files = state.get("files")
    if not isinstance(files, list) or any(
        not isinstance(path, str)
        or not path
        or Path(path).is_absolute()
        or ".." in Path(path).parts
        for path in files
    ):
        return None
    return set(files)


def _store_cpp_identity_pending(store: GraphStore, files: set[str]) -> None:
    # Publish completion before clearing retry state: interruption can cause
    # an extra retry, but cannot leave a stale version with no pending paths.
    if not files:
        store.set_metadata(_CPP_IDENTITY_METADATA_KEY, CPP_IDENTITY_VERSION)
    store.set_metadata(
        _CPP_IDENTITY_PENDING_KEY,
        json.dumps({"version": CPP_IDENTITY_VERSION, "files": sorted(files)}),
    )


def _run_python_resolver(store: GraphStore) -> Optional[dict]:
    """Run repository-wide Python import resolution without failing a build."""
    try:
        from .python_resolver import resolve_python_imports
        return resolve_python_imports(store)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("Python import resolver failed: %s", exc)
        return None


def _run_rescript_resolver(store: GraphStore) -> Optional[dict]:
    """Run the ReScript cross-module resolver, swallowing any failure so
    build never fails because of it. Returns stats or None on error.
    """
    try:
        from .rescript_resolver import resolve_rescript_cross_module
        return resolve_rescript_cross_module(store)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("ReScript cross-module resolver failed: %s", exc)
        return None


def _run_spring_resolver(store: GraphStore) -> Optional[dict]:
    """Run the Spring DI call resolver, swallowing any failure so
    build never fails because of it. Returns stats or None on error.
    """
    try:
        from .spring_resolver import resolve_spring_di_calls
        return resolve_spring_di_calls(store)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("Spring DI resolver failed: %s", exc)
        return None


def _run_aop_resolver(store: GraphStore) -> Optional[dict]:
    """Run the Spring AOP advice-to-target call resolver, swallowing any
    failure so build never fails because of it. Returns stats or None on error.
    """
    try:
        from .aop_resolver import resolve_aop_advice
        return resolve_aop_advice(store)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("AOP resolver failed: %s", exc)
        return None


def _run_spring_event_resolver(store: GraphStore) -> Optional[dict]:
    """Run the Spring application-event resolver without failing a build."""
    try:
        from .event_resolver import resolve_spring_events
        return resolve_spring_events(store)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Spring event resolver failed: %s", exc)
        return None


def _run_temporal_resolver(store: GraphStore) -> Optional[dict]:
    """Run the Temporal workflow/activity call resolver, swallowing any failure so
    build never fails because of it. Returns stats or None on error.
    """
    try:
        from .temporal_resolver import resolve_temporal_calls
        return resolve_temporal_calls(store)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("Temporal resolver failed: %s", exc)
        return None


def _run_hcl_resolver(store: GraphStore) -> Optional[dict]:
    """Run Terraform module-scope resolution without failing a build."""
    try:
        from .hcl_resolver import resolve_hcl_module_references
        return resolve_hcl_module_references(store)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("Terraform/HCL resolver failed: %s", exc)
        return None


def _run_scoped_resolver(store: GraphStore, repo_root: Path) -> Optional[dict]:
    """Resolve static/scoped ``Class::method`` calls without failing a build."""
    try:
        from .scoped_resolver import resolve_scoped_calls
        return resolve_scoped_calls(store, repo_root)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("Scoped call resolver failed: %s", exc)
        return None


def _run_doc_links(
    store: GraphStore,
    *,
    doc_files: Optional[list[str]] = None,
    names: Optional[set[str]] = None,
) -> Optional[dict]:
    """Link Markdown and RST sections to the code they cite.

    Runs after every other resolver, since any of them can add, move or drop
    a symbol a doc names. Best-effort like them: a failure costs the doc
    links, never the build. With no *doc_files* and *names* every section is
    checked; see :func:`~code_review_graph.doc_links.link_doc_sections`.
    """
    try:
        from .doc_links import link_doc_sections
        return link_doc_sections(store, doc_files=doc_files, names=names)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("Doc link pass failed: %s", exc)
        return None


def _doc_link_symbols(store: GraphStore, paths: list[str]) -> Optional[set[tuple[str, str]]]:
    """The symbols in *paths* a doc can link to, or None when unreadable."""
    from .doc_links import code_symbols_in_files

    try:
        return code_symbols_in_files(store._conn, paths)
    except sqlite3.Error as exc:
        logger.warning("Could not read symbols for the doc link pass: %s", exc)
        return None


def _doc_link_scope(
    store: GraphStore,
    paths: list[str],
    before: Optional[set[tuple[str, str]]],
) -> dict[str, Any]:
    """What an update's doc link pass must check, or ``{}`` to check it all.

    *paths* are the stored paths the update parsed or removed, and *before*
    their symbols as they were. A link depends only on a section's cites and
    on which symbols carry each cited name, so only the docs in *paths* and
    the names of symbols added or removed can change one.
    """
    after = _doc_link_symbols(store, paths) if before is not None else None
    if before is None or after is None:
        return {}
    return {
        "doc_files": [path for path in paths if _is_doc_path(path)],
        "names": {name for _, name in before ^ after},
    }


def _is_doc_path(path: str) -> bool:
    """Whether *path* is a Markdown or RST doc: parsed, but not a source file."""
    from .doc_links import DOC_EXTENSIONS

    return PurePosixPath(path).suffix.lower() in DOC_EXTENSIONS


def _run_helm_resolver(store: GraphStore) -> None:
    """Recompute dependencies on chart defaults from indexed YAML files."""
    from .helm import resolve_helm_values

    try:
        resolve_helm_values(store)
    except sqlite3.OperationalError as exc:
        logger.warning("Helm values resolution failed: %s", exc)


def _enrichment_skip_reason(enrich: Optional[bool]) -> Optional[str]:
    """Why the Jedi step does not run, or ``None`` when it was asked for.

    Opt-in: Jedi costs about a second per Python file, so having the
    ``enrichment`` extra installed (``[all]`` pulls it in) is not a request.
    *enrich* (CLI ``--enrich``) asks for it; ``None`` falls back to
    ``CRG_ENABLE_ENRICHMENT=1``. ``CRG_DISABLE_ENRICHMENT=1`` overrides both.
    """
    if os.environ.get("CRG_DISABLE_ENRICHMENT", "") == "1":
        return "disabled via CRG_DISABLE_ENRICHMENT"
    if enrich is None:
        enrich = os.environ.get("CRG_ENABLE_ENRICHMENT", "") == "1"
    return None if enrich else "not requested"


def _run_jedi_enrichment(
    store: GraphStore,
    repo_root: Path,
    files: Optional[list[str]] = None,
    enrich: Optional[bool] = None,
) -> Optional[dict]:
    """Run post-build Jedi call-resolution enrichment (optional extra).

    Resolves ``receiver.method()`` calls on lowercase receivers with Jedi.
    Runs only when asked for (see :func:`_enrichment_skip_reason`); otherwise
    Jedi is not even imported and the graph is exactly what it would be
    without this step. Best-effort like the other resolvers: skipped when
    the ``[enrichment]`` extra (jedi) is not installed and never fails a
    build.

    *files* limits the scan to those files (see ``enrich_jedi_calls``);
    ``None`` scans every Python file.
    """
    reason = _enrichment_skip_reason(enrich)
    if reason is not None:
        return {"skipped": True, "reason": reason}
    try:
        from .jedi_resolver import enrich_jedi_calls
        return enrich_jedi_calls(store, repo_root, files=files)
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("Jedi enrichment failed: %s", exc)
        return None


def _refresh_target_resolution(store: GraphStore) -> None:
    """Reclassify CALLS/REFERENCES targets after the cross-file resolvers.

    The resolvers above rewrite bare targets into qualified ones, so this has
    to run last. A failure here costs the query layer its stored certainty
    column, which every read falls back from safely, so it must never fail a
    build.
    """
    try:
        store.refresh_target_resolution()
    except Exception as exc:  # noqa: BLE001 - best-effort post-pass
        logger.warning("Target-resolution refresh failed: %s", exc)


# Default ignore patterns (in addition to .gitignore).
#
# ``**/<dir>/**`` patterns are safe-anywhere directory exclusions.  A leading
# slash anchors a pattern to the repository root, which prevents ambiguous
# output names such as ``build`` and ``dist`` from hiding nested source
# directories.  See: #91 and PR #92.
DEFAULT_IGNORE_PATTERNS = [
    "**/.code-review-graph/**",
    "**/node_modules/**",
    "**/.git/**",
    "**/.svn/**",
    "**/__pycache__/**",
    "*.pyc",
    "**/.venv/**",
    "**/venv/**",
    "/dist/**",
    "/build/**",
    "/.next/**",
    "/.nuxt/**",
    "/target/**",
    "/bin/**",
    "/obj/**",
    # PHP / Laravel / Composer
    "**/vendor/**",
    "/storage/**",
    "/bootstrap/cache/**",
    "/public/build/**",
    # Ruby / Bundler
    "**/.bundle/**",
    # Java / Kotlin / Gradle
    "**/.gradle/**",
    "*.jar",
    # Dart / Flutter
    "**/.dart_tool/**",
    "**/.pub-cache/**",
    # AWS CDK
    "**/cdk.out/**",
    # General
    "/coverage/**",
    "**/.cache/**",
    "/.tmp/**",
    "/tmp/**",  # nosec B108 -- repo-relative ignore glob, not a temp-file path
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.lock",
    "package-lock.json",
    "**/package-lock.json",
    "npm-shrinkwrap.json",
    "**/npm-shrinkwrap.json",
    "*.lock.json",
    "project.assets.json",
    "**/project.assets.json",
    "*.min.json",
    "pnpm-lock.yaml",
    "**/pnpm-lock.yaml",
    "yarn.lock",
    "*.db",
    "*.sqlite",
    "*.db-journal",
    "*.db-wal",
]

# Build-output directories that ``DEFAULT_IGNORE_PATTERNS`` only anchors at the
# repository root.  A nested copy is ignored as well, but only when a sibling
# manifest proves the directory is that module's build output — ``moduleA/pom.xml``
# next to ``moduleA/target/``.  Without that evidence the nested directory keeps
# being parsed and watched, so the root anchoring from #91/#92 still protects
# everyone whose nested ``build/`` or ``dist/`` holds real sources.  See: #811.
NESTED_OUTPUT_DIR_MARKERS: dict[str, frozenset[str]] = {
    "vendor": frozenset({
        "composer.json",
        "go.mod",
        "go.work",
        "Gemfile",
        "Rakefile",
        "Cargo.toml",
    }),
    "target": frozenset({"pom.xml", "Cargo.toml", "build.sbt"}),
    "build": frozenset({
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
    }),
    ".next": frozenset({
        "next.config.js",
        "next.config.mjs",
        "next.config.cjs",
        "next.config.ts",
    }),
    ".nuxt": frozenset({"nuxt.config.js", "nuxt.config.mjs", "nuxt.config.ts"}),
}

_RULE_FILE_NAMES = frozenset({".code-review-graphignore", ".gitignore"}).union(
    *NESTED_OUTPUT_DIR_MARKERS.values()
)


def changes_file_rules(path: str) -> bool:
    """True when a change to *path* can change which files the graph holds.

    That is an ignore file, a manifest that marks a nested build-output
    folder, or a gemspec. A pass over named files cannot apply such a change,
    so it needs a rescan.
    """
    name = PurePosixPath(path.replace("\\", "/")).name
    return name in _RULE_FILE_NAMES or name.endswith(".gemspec")


def graph_holds_files(repo_root: Path, store: GraphStore, files: Iterable[str]) -> bool:
    """True when the graph already holds every one of *files* (relative paths).

    A pass over named files parses them as they are. It does not ask Git
    whether a file is ignored, or check the install manifest, the way change
    discovery does for a new file. So a named file the graph does not hold
    yet needs a rescan instead.
    """
    root = _canonical_repo_root(repo_root)
    return all(
        next(store.iter_nodes_by_file(str(root / path)), None) is not None for path in files
    )


def files_git_would_take(
    repo_root: Path, store: GraphStore, files: Iterable[str],
) -> list[str] | None:
    """The named *files* change discovery would read, or None when Git cannot say.

    For a pass that cannot ask Git what changed since the graph's commit (there
    is none, or it is gone). A file the graph holds is kept. A new one is kept
    only when Git tracks it, or lists it as untracked and not ignored, and
    install did not write it: what a full build would take.
    """
    root = _canonical_repo_root(repo_root)
    named = list(files)
    new = {path for path in named if not graph_holds_files(root, store, [path])}
    if not new:
        return named
    try:
        known = set(_get_untracked_files(root, require_vcs=True))
    except ChangeDiscoveryError as exc:
        logger.warning("Cannot ask Git about new files in %s: %s", root, exc)
        return None
    known.update(get_all_tracked_files(root))
    return [path for path in named if path not in new or path in known]


# Bounds for the nested build-output scan.  The scan only lists directories
# (no file stats), stops at ``CRG_MODULE_SCAN_DEPTH`` levels, never descends
# into an already-ignored tree, and its result is cached per repository so
# incremental updates never pay for it twice inside the TTL.
_MODULE_SCAN_DEPTH = env_int("CRG_MODULE_SCAN_DEPTH", 3)
_MODULE_SCAN_MAX_DIRS = env_int("CRG_MODULE_SCAN_MAX_DIRS", 2000)
_MAX_NESTED_OUTPUT_PATTERNS = 200
_NESTED_IGNORE_TTL_SECONDS = env_float("CRG_NESTED_IGNORE_TTL", 300.0)

_nested_ignore_cache: dict[
    tuple[str, tuple[str, ...], tuple[str, ...]], tuple[float, list[str]]
] = {}
_nested_ignore_lock = threading.Lock()


def find_svn_root(start: Path | None = None) -> Optional[Path]:
    """Walk up from start to find the SVN working copy root.

    For SVN 1.7+, there is a single ``.svn`` at the WC root.
    For older SVN, every directory has ``.svn`` — we return the topmost one
    found so that the WC root is correctly identified.
    """
    current = start or Path.cwd()
    candidate: Optional[Path] = None
    while current != current.parent:
        if (current / ".svn").exists():
            candidate = current
        current = current.parent
    if (current / ".svn").exists():
        candidate = current
    return candidate


def _enclosing_home(start: Path) -> Path | None:
    try:
        home = Path.home().resolve()
        return home if home in start.resolve().parents else None
    except (OSError, RuntimeError):
        return None


def find_repo_root(
    start: Path | None = None,
    stop_at: Path | None = None,
) -> Optional[Path]:
    """Walk up from ``start`` to find the nearest ``.git`` directory or SVN working copy root.

    When starting below the user's home, do not include home in the Git
    search. A dotfiles repo there is not the repository for every project.

    Args:
        start: Starting directory.  Defaults to ``Path.cwd()``.
        stop_at: Optional boundary — if provided, the walk examines
            ``stop_at`` for a ``.git`` directory and then stops without
            crossing above it.  Useful for tests that create a synthetic
            repo under ``tmp_path`` (so the walk does not accidentally
            climb into a developer's home-directory dotfiles repo) and
            for any production caller that wants to bound the ancestor
            walk — e.g. multi-repo orchestrators, CI containers with
            bind-mounted volumes, embedded sandboxes.  See #241.

    Returns:
        The first ancestor containing ``.git`` or an SVN working copy,
        or ``None`` if no ancestor up to and including ``stop_at`` (when
        set) or the filesystem root (when ``stop_at is None``) contains one.
    """
    current = start or Path.cwd()
    home = _enclosing_home(current)
    while True:
        if home is not None and current.resolve() == home:
            if stop_at == current:
                return None
            break
        if (current / ".git").exists():
            return current
        if current == current.parent:
            break
        if stop_at is not None and current == stop_at:
            return None
        current = current.parent
    # No Git root found — try SVN
    return find_svn_root(start)


def detect_vcs(root: Path) -> str:
    """Return the nearest Git or SVN working copy containing *root*."""
    current = root
    home = _enclosing_home(current)
    search_git = True
    while True:
        if home is not None and current.resolve() == home:
            search_git = False
        if search_git and (current / ".git").exists():
            return "git"
        if (current / ".svn").exists():
            return "svn"
        if current == current.parent:
            break
        current = current.parent
    return "none"


def _git_worktree_prefix(repo_root: Path) -> str:
    """Return the path from the Git root to a requested subproject root."""
    requested_root = Path(repo_root).expanduser().resolve()
    current = requested_root
    while True:
        if (current / ".git").exists():
            if current == requested_root:
                return ""
            return requested_root.relative_to(current).as_posix()
        if current == current.parent:
            return ""
        current = current.parent


def find_project_root(
    start: Path | None = None,
    stop_at: Path | None = None,
) -> Path:
    """Find the project root.

    Resolution order (highest precedence first):

    1. ``CRG_REPO_ROOT`` environment variable — explicit override for
       anyone scripting the CLI from outside the repo (CI jobs, daemons,
       multi-repo orchestrators). See: #155
    2. Git repository root via :func:`find_repo_root` from ``start``,
       honoring ``stop_at`` if provided.
    3. ``start`` itself (or cwd if no start given).

    ``stop_at`` is forwarded to :func:`find_repo_root` so callers that
    want to bound the ancestor walk (typically tests; see #241) can do so
    without having to call ``find_repo_root`` directly.
    """
    env_override = os.environ.get("CRG_REPO_ROOT", "").strip()
    if env_override:
        p = Path(env_override).expanduser().resolve()
        if p.exists():
            return p
    root = find_repo_root(start, stop_at=stop_at)
    if root:
        return root
    return start or Path.cwd()


def _write_data_dir_gitignore(data_dir: Path) -> None:
    """Write .gitignore file in data directory if it doesn't exist.

    The gitignore contains a single '*' to prevent accidental commits.
    """
    inner_gitignore = data_dir / ".gitignore"
    try:
        # Only ever a new file: O_EXCL fails on anything already there, a
        # link included, so nothing is written through one. `encoding="utf-8"`
        # is REQUIRED: the em-dash below is U+2014, outside cp1252, and
        # Windows would otherwise write a file that fails to decode as UTF-8
        # (see issue #239).
        fd = open_no_follow(inner_gitignore, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(
                "# Auto-generated by code-review-graph — do not commit database files.\n"
                "# The graph.db contains absolute paths and code structure metadata.\n"
                "*\n"
            )
    except OSError:
        # Already there, or the data dir is read-only (rare); either way it
        # is a best-effort guard.
        pass


def _create_data_dir(data_dir: Path) -> None:
    """Create the data directory, or say why it could not be created.

    ``GraphStore`` already reports a directory it cannot *write* to as one
    ``Error: ...`` line naming ``CRG_DATA_DIR``. A directory that cannot be
    *created* is the same failure one step earlier, and reached the user as a
    ``PermissionError`` traceback out of ``pathlib.mkdir`` because it happens
    while the path is still being resolved, before any store exists.
    """
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GraphStoreError(
            f"cannot create the graph data directory at {data_dir} ({exc}). "
            f"Check the permissions on {data_dir.parent}, or set CRG_DATA_DIR "
            "to a writable directory."
        ) from exc
    _write_data_dir_gitignore(data_dir)


def get_data_dir(repo_root: Path, *, create: bool = True) -> Path:
    """Return the directory where this project's graph data lives.

    Resolution priority:
    1. Registry entry for this repo (set via --data-dir)
    2. CRG_DATA_DIR environment variable (global override)
    3. Default: <repo>/.code-review-graph/

    A missing registered directory is ignored when a local graph.db already
    exists, so an expired temporary relocation cannot strand that graph.

    By default, ``<repo_root>/.code-review-graph``. If the
    ``CRG_DATA_DIR`` environment variable is set, it is used verbatim
    instead — letting you keep graphs outside the working tree (useful
    for ephemeral workspaces, Docker volumes, or shared caches). See: #155

    By default the directory is created if it does not already exist; an
    inner ``.gitignore`` (with ``*``) is written so any accidentally-nested
    files never get committed. Both are idempotent. Pass ``create=False``
    when resolving the path for a read-only existence check.

    Raises:
        DataFolderError: the default folder is a link, or Git tracks files
            in it (see :func:`data_links.check_default_data_dir`).
    """
    # Check registry first
    try:
        from .registry import Registry, default_registry_path

        # Registry construction creates its parent directory. A read-only
        # lookup must skip it entirely when no registry file exists.
        if create or default_registry_path().is_file():
            registry_data_dir = Registry().get_data_dir_for_repo(str(repo_root))
            if registry_data_dir:
                data_dir = Path(registry_data_dir).resolve()
                local_dir = repo_root / ".code-review-graph"
                if not data_dir.exists() and (local_dir / "graph.db").is_file():
                    logger.warning(
                        "Registered graph directory %s is missing; falling back to "
                        "normal resolution (local graph: %s).",
                        data_dir, local_dir,
                    )
                else:
                    if create:
                        _create_data_dir(data_dir)
                    return data_dir
    except Exception as exc:
        # If registry lookup fails, log and fall through to other methods
        logger.debug("Registry lookup failed for %s: %s", repo_root, exc)

    # Check environment variable
    env_override = os.environ.get("CRG_DATA_DIR", "").strip()
    if env_override:
        data_dir = Path(env_override).expanduser().resolve()
    else:
        data_dir = repo_root / ".code-review-graph"
        # It sits in the checkout, so a clone can make it a link or put
        # files in it.
        check_default_data_dir(repo_root, data_dir)

    if create:
        _create_data_dir(data_dir)

    return data_dir


def get_db_path(repo_root: Path, *, read_only: bool = False) -> Path:
    """Determine the database path for a repository.

    Respects ``CRG_DATA_DIR`` (see :func:`get_data_dir`). Migrates a
    legacy top-level ``.code-review-graph.db`` file into the new
    directory when it exists (WAL/SHM side-files are discarded). Pass
    ``read_only=True`` to resolve the current path without creating a data
    directory, migrating a legacy database, or deleting side-files.
    """
    forced_read_only = read_only_requested()
    no_writes = read_only or forced_read_only
    crg_dir = get_data_dir(repo_root, create=not no_writes)
    new_db = crg_dir / "graph.db"

    if no_writes:
        legacy_db = repo_root / ".code-review-graph.db"
        default_dir = repo_root / ".code-review-graph"
        if (
            forced_read_only
            and not new_db.exists()
            and legacy_db.is_file()
            and crg_dir.resolve() == default_dir.resolve()
            and _legacy_db_usable(repo_root, legacy_db)
        ):
            return legacy_db
        return new_db

    _prepare_db_path(repo_root, new_db)
    return new_db


def _legacy_db_usable(repo_root: Path, legacy_db: Path) -> bool:
    """Whether the old top-level ``.code-review-graph.db`` may become the graph.

    One that is a link, or that Git tracks, came with the checkout. It is left
    where it is, and a new graph is built in the data folder instead.
    """
    try:
        check_legacy_database(repo_root, legacy_db)
    except DataFolderError as exc:
        logger.warning("%s It is left as it is.", exc)
        return False
    return True


def _prepare_db_path(repo_root: Path, new_db: Path) -> None:
    """Prepare an already resolved database path, under the writer's lock."""
    _create_data_dir(new_db.parent)

    # Migrate legacy database if present (only meaningful when the
    # legacy file sits at the repo root — if CRG_DATA_DIR is set we
    # skip the migration because there's no relationship between the
    # legacy location and the new one).
    legacy_db = repo_root / ".code-review-graph.db"
    if legacy_db.exists() and not new_db.exists():
        if not _legacy_db_usable(repo_root, legacy_db):
            return  # its side files are left alone too
        legacy_db.rename(new_db)
    # Discard stale WAL/SHM side-files from the old location
    for suffix in ("-wal", "-shm", "-journal"):
        side = repo_root / f".code-review-graph.db{suffix}"
        if side.exists():
            side.unlink()


def ensure_repo_gitignore_excludes_crg(repo_root: Path) -> str:
    """Ensure repo-level .gitignore excludes ``.code-review-graph/``.

    Returns one of:
    - ``created``: .gitignore was created with the entry
    - ``updated``: entry was appended to existing .gitignore
    - ``already-present``: no changes were needed
    """
    gitignore_path = repo_root / ".gitignore"
    existing = (
        install_plan.read_text(gitignore_path, encoding="utf-8")
        if install_plan.exists(gitignore_path)
        else ""
    )

    for raw_line in existing.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line == ".code-review-graph" or line.startswith(".code-review-graph/"):
            return "already-present"

    block = "# Added by code-review-graph\n.code-review-graph/\n"
    prefix = "\n" if existing and not existing.endswith("\n") else ""
    install_plan.write_text(gitignore_path, existing + prefix + block)

    if existing:
        return "updated"
    return "created"


def _load_ignore_patterns(repo_root: Path) -> list[str]:
    """Load ignore patterns from .code-review-graphignore file.

    A line starting with ``!`` keeps a path out of the automatic nested
    build-output detection (see :data:`NESTED_OUTPUT_DIR_MARKERS`); it does not
    negate the explicit patterns, which keep their existing meaning.
    The default vendor exclusion applies to Composer, Go, Ruby and Cargo projects
    identified by root manifests. Nested manifests exclude their sibling
    vendor/ directory; other repositories can explicitly ignore vendor/.
    """
    vendor_dependencies = any(
        (repo_root / manifest).is_file() for manifest in NESTED_OUTPUT_DIR_MARKERS["vendor"]
    ) or any(path.is_file() for path in repo_root.glob("*.gemspec"))
    patterns = [
        pattern for pattern in DEFAULT_IGNORE_PATTERNS
        if pattern != "**/vendor/**" or vendor_dependencies
    ]
    keep: list[str] = []
    ignore_file = repo_root / IGNORE_FILE_NAME
    if ignore_file.exists():
        for line in ignore_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                if line.startswith("!"):
                    keep.append(line[1:].strip().strip("/"))
                    continue
                # Directory names without a slash match at any depth, as in
                # .gitignore. A leading slash remains an explicit root anchor.
                if line.endswith("/"):
                    prefix = line[:-1]
                    if prefix.startswith("/") or "/" in prefix:
                        line = f"{prefix}/**"
                    else:
                        line = f"**/{prefix}/**"
                elif line.endswith("/**") and not line.startswith(("/", "**/")):
                    prefix = line[:-3]
                    if "/" in prefix:
                        line = f"/{line}"
                    else:
                        line = f"**/{line}"
                if line:
                    patterns.append(line)
    patterns.extend(_nested_output_ignore_patterns(repo_root, patterns, tuple(keep)))
    return patterns


def _should_ignore(path: str, patterns: list[str]) -> bool:
    """Check if a path matches any ignore pattern.

    ``**/<dir>/**`` and unanchored single-directory patterns match at any
    depth. A leading slash anchors a pattern to the repository root.
    """
    normalized = path.replace("\\", "/").lstrip("/")
    parts = PurePosixPath(normalized).parts
    for pattern in patterns:
        anchored = pattern.startswith("/")
        candidate = pattern[1:] if anchored else pattern

        if candidate.startswith("**/") and candidate.endswith("/**"):
            segment = candidate[3:-3]
            if segment and segment in parts:
                return True
            continue

        if candidate.endswith("/**"):
            prefix = tuple(part for part in candidate[:-3].split("/") if part)
            if not prefix:
                continue
            if anchored or len(prefix) > 1:
                if parts[: len(prefix)] == prefix:
                    return True
            elif prefix[0] in parts:
                return True
            continue

        if fnmatch.fnmatch(normalized, candidate):
            return True
    return False


def _child_directories(directory: Path) -> list[tuple[str, bool]]:
    """List ``directory`` once, returning ``(name, is_dir)`` for its entries.

    Symlinked directories are reported as non-directories so no walk follows
    them out of the repository.  Returns an empty list for anything that
    cannot be listed — an unreadable directory is not worth a failed watch.
    """
    try:
        with os.scandir(directory) as entries:
            listing: list[tuple[str, bool]] = []
            for entry in entries:
                try:
                    listing.append((entry.name, entry.is_dir(follow_symlinks=False)))
                except OSError:  # pragma: no cover - vanished mid-scan
                    continue
    except OSError as exc:
        logger.debug("Cannot list %s: %s", directory, exc)
        return []
    listing.sort()
    return listing


def _scan_nested_output_dirs(
    repo_root: Path,
    base_patterns: list[str],
    max_depth: int = _MODULE_SCAN_DEPTH,
    max_dirs: int = _MODULE_SCAN_MAX_DIRS,
) -> list[str]:
    """Find nested build-output directories that a sibling manifest confirms.

    Returns root-anchored ignore patterns such as ``/moduleA/target/**``.  The
    walk lists directories only, skips trees the base patterns already ignore,
    and is bounded by *max_depth* and *max_dirs*.
    """
    patterns: list[str] = []
    queue: list[tuple[Path, int]] = [(repo_root, 0)]
    visited = 0
    while queue:
        directory, depth = queue.pop()
        visited += 1
        if visited > max_dirs:
            logger.debug("Nested output scan hit the %d directory cap", max_dirs)
            break
        listing = _child_directories(directory)
        subdirectories = {name for name, is_dir in listing if is_dir}
        file_names = {name for name, is_dir in listing if not is_dir}
        flagged: set[str] = set()
        if depth > 0:
            for output_dir, markers in NESTED_OUTPUT_DIR_MARKERS.items():
                # A watch can start before the first build creates its output.
                # Reserve that path now, without rescanning on each file event.
                has_marker = bool(file_names & markers) or (
                    output_dir == "vendor" and any(name.endswith(".gemspec") for name in file_names)
                )
                if has_marker and output_dir not in file_names:
                    relative = (directory / output_dir).relative_to(repo_root).as_posix()
                    patterns.append(f"/{relative}/**")
                    flagged.add(output_dir)
                    if len(patterns) >= _MAX_NESTED_OUTPUT_PATTERNS:
                        logger.debug("Nested output scan hit the pattern cap")
                        return patterns
        if depth >= max_depth:
            continue
        for name in subdirectories:
            if name in flagged:
                continue
            child = directory / name
            if _should_ignore(child.relative_to(repo_root).as_posix(), base_patterns):
                continue
            queue.append((child, depth + 1))
    return patterns


def _nested_output_ignore_patterns(
    repo_root: Path,
    base_patterns: list[str],
    keep: tuple[str, ...] = (),
) -> list[str]:
    """Cached wrapper around :func:`_scan_nested_output_dirs`.

    The result is reused for ``_NESTED_IGNORE_TTL_SECONDS`` so a long-running
    watch pays for the scan once, not on every incremental update, while a
    module added later is still picked up without a restart.  Set
    ``CRG_NESTED_OUTPUT_SCAN=0`` to turn the whole thing off, or list
    ``!some/path`` in ``.code-review-graphignore`` to spare one directory.

    Excluding a directory removes its files from the graph, so the result is
    logged at info level: an unexpected exclusion has to be discoverable from
    a normal build, not only by diffing file counts.
    """
    if os.environ.get("CRG_NESTED_OUTPUT_SCAN", "1").strip().lower() in ("0", "false", "no"):
        return []
    # The base patterns decide which trees the scan skips, so a scan made under
    # other patterns (a root manifest since removed, say) cannot be reused.
    key = (str(repo_root), keep, tuple(base_patterns))
    now = time.monotonic()
    with _nested_ignore_lock:
        cached = _nested_ignore_cache.get(key)
        if cached is not None and now - cached[0] < _NESTED_IGNORE_TTL_SECONDS:
            return list(cached[1])
    patterns = _scan_nested_output_dirs(repo_root, base_patterns)
    if keep:
        spared = {entry.replace("\\", "/").strip("/") for entry in keep}
        patterns = [
            pattern for pattern in patterns if pattern[1:-3] not in spared
        ]
    if patterns:
        logger.info(
            "Excluding %d nested build-output director%s (a sibling manifest marks "
            "them as build output; keep one with '!<path>' in "
            ".code-review-graphignore): %s",
            len(patterns),
            "y" if len(patterns) == 1 else "ies",
            ", ".join(pattern[1:-3] for pattern in patterns[:10])
            + (" …" if len(patterns) > 10 else ""),
        )
    with _nested_ignore_lock:
        _nested_ignore_cache[key] = (time.monotonic(), patterns)
    return list(patterns)


def clear_nested_ignore_cache(repo_root: Path | None = None) -> None:
    """Drop cached output patterns for one repository, or all repositories."""
    with _nested_ignore_lock:
        if repo_root is None:
            _nested_ignore_cache.clear()
        else:
            for key in list(_nested_ignore_cache):
                if key[0] == str(repo_root):
                    del _nested_ignore_cache[key]


def _is_binary(path: Path) -> bool:
    """Quick heuristic: check if file appears to be binary."""
    try:
        with path.open("rb") as handle:
            chunk = handle.read(8192)
        return b"\x00" in chunk
    except (OSError, PermissionError):
        return True


# When True, `git ls-files --recurse-submodules` is used so that files
# inside git submodules are included in the graph.  Opt-in via env var;
# can also be overridden per-call through function parameters.
_RECURSE_SUBMODULES = os.environ.get("CRG_RECURSE_SUBMODULES", "").lower() in ("1", "true", "yes")


def _git_branch_info(repo_root: Path) -> tuple[str, str]:
    """Return (branch_name, head_sha) for the current repo state."""
    branch = ""
    sha = ""
    try:
        result = run_git(
            ["rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True, encoding='utf-8', errors='replace',
            cwd=str(repo_root),
            timeout=_GIT_TIMEOUT,
        )
        if result.returncode == 0:
            branch = result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError, UnicodeDecodeError):
        pass
    try:
        result = run_git(
            ["rev-parse", "HEAD"],
            capture_output=True,
            text=True, encoding='utf-8', errors='replace',
            cwd=str(repo_root),
            timeout=_GIT_TIMEOUT,
        )
        if result.returncode == 0:
            sha = result.stdout.strip()
    except (subprocess.TimeoutExpired, FileNotFoundError, UnicodeDecodeError):
        pass
    return branch, sha


def _svn_revision_info(repo_root: Path) -> tuple[str, str]:
    """Return (branch_path, revision_str) for the current SVN working copy."""
    branch = ""
    rev = ""
    try:
        result = subprocess.run(
            ["svn", "info", "--non-interactive"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(repo_root), timeout=_GIT_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if line.startswith("URL: "):
                    url = line[5:].strip()
                    # Extract trunk/branches/tags segment from SVN URL
                    for marker in ("/branches/", "/tags/", "/trunk"):
                        if marker in url:
                            idx = url.index(marker)
                            branch = url[idx:].lstrip("/")
                            break
                    if not branch and url:
                        branch = url.rstrip("/").split("/")[-1]
                elif line.startswith("Revision: "):
                    rev = line[10:].strip()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    return branch, rev


_SAFE_GIT_REF = re.compile(r"^[A-Za-z0-9_.~^/@{}\-]+$")
_SAFE_SVN_REV = re.compile(r"^r?\d+(:r?\d+|:HEAD|:BASE|:COMMITTED)?$", re.IGNORECASE)


def _decode_name_status_paths(output: bytes) -> list[str]:
    """Decode ``git diff --name-status -z`` output into a list of paths.

    Renames and copies (``R<score>``/``C<score>`` records) carry two paths —
    the old and the new one.  Both are emitted so the old path flows through
    the purge loop in :func:`incremental_update`; otherwise a rename leaves
    the old path's nodes and edges in the graph and the incremental result
    diverges from a full rebuild.
    """
    fields = [os.fsdecode(f) for f in output.split(b"\0") if f]
    paths: list[str] = []
    seen: set[str] = set()
    i = 0
    while i < len(fields):
        status = fields[i]
        takes_two = status[:1] in ("R", "C")
        entry = fields[i + 1 : i + (3 if takes_two else 2)]
        i += 3 if takes_two else 2
        for path in entry:
            if path not in seen:
                seen.add(path)
                paths.append(path)
    return paths


def _store_vcs_metadata(repo_root: Path, store: "GraphStore") -> bool:
    """Persist VCS branch/revision info and report whether its anchor was stored."""
    # The root the stored absolute ``file_path`` values were built from.
    # Consumers that read a path convention out of a file path (``tests/``,
    # ``src/test/``) need it to know where the repository starts; without it
    # they would read the directories above the checkout. See #1023.
    store.set_metadata("repo_root", str(repo_root))
    vcs = detect_vcs(repo_root)
    if vcs == "git":
        branch, sha = _git_branch_info(repo_root)
        if branch:
            store.set_metadata("git_branch", branch)
        if sha:
            store.set_metadata("git_head_sha", sha)
            return True
    elif vcs == "svn":
        branch, rev = _svn_revision_info(repo_root)
        if branch:
            store.set_metadata("svn_branch", branch)
        if rev:
            store.set_metadata("svn_revision", rev)
            return True
    return False


def _commit_object_exists(repo_root: Path, ref: str) -> bool:
    """Return True if *ref* resolves to a commit object present in the repo.

    This is an object-existence check, not an ancestry check: a commit that is
    only reachable from a branch we have since switched away from is still a
    valid ``git diff`` base, so we must accept it. Any git failure (missing
    binary, timeout, unknown ref) is treated as "not usable".
    """
    if not ref or ref.startswith("-") or not _SAFE_GIT_REF.fullmatch(ref):
        return False
    try:
        result = run_git(
            ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
            cwd=str(repo_root),
            timeout=_GIT_TIMEOUT,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def resolve_incremental_base(repo_root: Path, store: "GraphStore") -> str | None:
    """Resolve the automatic diff base for a default incremental update.

    The graph records the commit it was last built at (``git_head_sha``). Using
    that as the diff base lets a single ``update`` reconcile every change since
    the graph was last in sync, instead of only the most recent commit, which
    is what a fixed ``HEAD~1`` base does. That fixed base silently misses work
    that arrived through a multi-commit pull, rebase, or branch switch.

    Returns:
        - the stored commit SHA when it is still a usable diff base;
        - ``"HEAD~1"`` for SVN or non-git working copies, whose change
          discovery ignores or reinterprets the base anyway;
        - ``None`` for a git repo with no usable anchor (a fresh or legacy
          database, or a stored commit lost to a history rewrite or shallow
          clone), signalling the caller to do a full rebuild rather than
          diff against a wrong base.
    """
    if detect_vcs(repo_root) != "git":
        return "HEAD~1"
    stored = store.get_metadata("git_head_sha")
    if stored and _commit_object_exists(repo_root, stored):
        return stored
    return None


def resolve_review_base(
    repo_root: Path,
    base: str,
    *,
    timeout: float | None = None,
    require_vcs: bool = False,
) -> str:
    """Resolve a branch-like Git review base to its common ancestor with HEAD.

    ``git diff <branch>`` compares the two tips and therefore includes commits
    made only on the base branch after the reviewed branch diverged.  GitHub's
    "Files changed" view instead uses the merge base.  Preserve explicit
    commit/revision inputs, but translate local and remote-tracking branch
    refs to that common ancestor.

    If ref detection or merge-base resolution fails (for example in a shallow
    clone), return *base* unchanged so callers retain the existing diff
    behaviour rather than silently reporting no changes.

    Args:
        repo_root: Repository root directory.
        base: Git ref to resolve.
        timeout: Seconds allowed for each Git subprocess. ``None`` (default)
            uses the general ``CRG_GIT_TIMEOUT`` budget; the change-discovery
            chain passes the shorter :func:`discovery_timeout` instead.
        require_vcs: Raise
            :class:`~code_review_graph.errors.ChangeDiscoveryError` when git
            cannot be run or overruns *timeout*, instead of returning *base*
            unresolved.

            Falling back to the unresolved ref is right for a shallow clone,
            where there genuinely is no merge base, and wrong for a timeout:
            the caller then diffs two tips instead of the common ancestor and
            silently scopes the review to the base branch's commits too. The
            shorter the budget, the likelier that is, so the discovery chain
            asks to be told.
    """
    if timeout is None:
        timeout = _GIT_TIMEOUT
    if (
        detect_vcs(repo_root) != "git"
        or not base
        or base.startswith("-")
        or not _SAFE_GIT_REF.fullmatch(base)
    ):
        return base

    try:
        symbolic = run_git(
            ["rev-parse", "--symbolic-full-name", "--verify", base],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(repo_root),
            timeout=timeout,
        )
        symbolic_ref = symbolic.stdout.strip()
        if symbolic.returncode != 0 or not symbolic_ref.startswith(
            ("refs/heads/", "refs/remotes/")
        ):
            return base

        result = run_git(
            ["merge-base", base, "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(repo_root),
            timeout=timeout,
        )
        resolved = result.stdout.strip()
        if result.returncode == 0 and re.fullmatch(r"[0-9a-fA-F]{40,64}", resolved):
            return resolved
    except (OSError, subprocess.TimeoutExpired) as exc:
        if require_vcs:
            raise _vcs_unavailable("git", exc, timeout=timeout) from exc

    logger.debug("Could not resolve review merge base for %s; using it directly", base)
    return base


def _vcs_unavailable(
    tool: str, exc: BaseException, *, timeout: float | None = None,
) -> ChangeDiscoveryError:
    """Describe a VCS command that could not be run at all.

    Missing binary and timeout are the two failures that say nothing about
    the working tree, so a caller must never read them as "nothing changed".

    *timeout* is the budget that actually expired. It matters which one is
    named: change discovery runs on :func:`~.constants.discovery_timeout`,
    and telling that caller to raise ``CRG_GIT_TIMEOUT`` would send them to a
    knob that does not govern the call they just made.
    """
    if isinstance(exc, subprocess.TimeoutExpired):
        budget = _GIT_TIMEOUT if timeout is None else timeout
        knob = (
            "CRG_GIT_TIMEOUT"
            if timeout is None or budget >= _GIT_TIMEOUT
            else "CRG_DISCOVERY_TIMEOUT"
        )
        return ChangeDiscoveryError(
            f"could not determine the changes: {tool} timed out after "
            f"{budget:g}s. Raise {knob}, or re-run when the "
            "repository is not busy."
        )
    return ChangeDiscoveryError(
        f"could not determine the changes: {tool} could not be run ({exc}). "
        f"Install {tool} and make sure it is on PATH."
    )


def get_changed_files(
    repo_root: Path,
    base: str = "HEAD~1",
    *,
    strict: bool = False,
    timeout: float | None = None,
    require_vcs: bool = False,
) -> list[str]:
    """Get list of changed files via git diff or svn status.

    Git results also include untracked, non-ignored files so newly created
    source files reach incremental indexing before they are staged.

    For SVN working copies the *base* parameter is ignored; modified/added/
    deleted files are detected from ``svn status``.  Pass an SVN revision
    range (e.g. ``"r100:HEAD"``) as *base* to compare against a specific
    revision instead.  When *strict* is true, Git discovery failures raise
    instead of being reported as an empty change list.

    Args:
        repo_root: Repository root directory.
        base: Git ref (or SVN revision range) to diff against.
        strict: Raise instead of returning ``[]`` when Git discovery fails.
        timeout: Seconds allowed for each subprocess. ``None`` (default) uses
            the general ``CRG_GIT_TIMEOUT`` budget, which is what build,
            incremental update and watch want; the read-only change-discovery
            chain passes the shorter :func:`discovery_timeout` instead.
        require_vcs: The narrower half of *strict*, for callers whose whole
            answer is "these files changed": it raises
            :class:`~code_review_graph.errors.ChangeDiscoveryError` when the
            VCS binary is missing or times out, but keeps the documented
            fallback for a base ref that simply does not resolve (a repository
            with no commits still has to work). Returning ``[]`` for a VCS that
            could not be run is what let ``detect-changes`` report a clean tree
            it never looked at.

            It is also what makes the short *timeout* above safe to use: a
            budget that is exhausted has to be reported, not rounded down to
            "no changes".
    """
    if timeout is None:
        timeout = _GIT_TIMEOUT
    if detect_vcs(repo_root) == "svn":
        return _get_svn_changed_files(
            repo_root,
            base if _SAFE_SVN_REV.match(base) else None,
            timeout=timeout,
            require_vcs=require_vcs or strict,
        )
    # Git path
    if base.startswith("-") or not _SAFE_GIT_REF.fullmatch(base):
        logger.warning("Invalid git ref rejected: %s", base)
        if strict:
            raise ChangeDiscoveryError(f"invalid git diff base: {base}")
        return []
    try:
        # --name-status (not --name-only): renames/copies must report BOTH
        # paths, or the old path never reaches the purge loop (issue #684).
        result = run_git(
            ["diff", "--relative", "--name-status", "-z", base, "--", "."],
            capture_output=True,
            cwd=str(repo_root),
            timeout=timeout,
        )
        if result.returncode != 0:
            if strict:
                raise ChangeDiscoveryError(
                    f"git diff failed while discovering changed files (rc={result.returncode})"
                )
            # An unresolved base (for example HEAD~1 in a one-commit repo)
            # cannot describe working-tree edits. Fall back to status so both
            # staged and unstaged tracked changes, plus untracked files, survive.
            return get_staged_and_unstaged(
                repo_root,
                timeout=timeout,
                require_vcs=require_vcs,
            )
        if result.returncode != 0:
            logger.warning("git diff failed while discovering changed files")
            return []
        changed = _decode_name_status_paths(result.stdout)
        if not changed:
            # An empty commit diff can coexist with tracked worktree edits
            # restored to the base contents. Preserve those edits before
            # merging untracked paths, which would otherwise make this list
            # look non-empty to discover_review_changes and skip its fallback.
            return get_staged_and_unstaged(
                repo_root,
                timeout=timeout,
                require_vcs=require_vcs or strict,
            )
        untracked = _get_untracked_files(
            repo_root,
            timeout=timeout,
            require_vcs=require_vcs or strict,
        )
        return list(dict.fromkeys([*changed, *untracked]))
    except (OSError, subprocess.TimeoutExpired) as exc:
        if strict:
            raise ChangeDiscoveryError("git change discovery failed") from exc
        if require_vcs:
            raise _vcs_unavailable("git", exc, timeout=timeout) from exc
        return []


def _find_content_mismatches(
    repo_root: Path,
    store: "GraphStore",
    only: set[str] | None = None,
) -> tuple[list[str], dict[str, str], set[str]]:
    """Find indexed files whose bytes differ from the graph's last parsed hash.

    Also returns the stored spellings of every file read that is not binary,
    so stale-file reconciliation can reuse this pass instead of reading the
    repository a second time.

    Git diffs compare the working tree with a base commit.  If a file is
    changed, incrementally indexed, and then reverted before the next update,
    that diff is empty even though the graph still represents the intermediate
    content.  Comparing indexed hashes with the files on disk catches that
    round trip and also catches a reverted file when another path keeps the
    git diff non-empty.
    """
    mismatched_files: list[str] = []
    current_hashes: dict[str, str] = {}
    text_files: set[str] = set()

    for stored_path, stored_hash in store.get_file_hashes().items():
        if only is not None and stored_path not in only:
            continue
        path = Path(stored_path)
        if not path.is_absolute():
            path = repo_root / path
        try:
            relative_path = path.relative_to(repo_root).as_posix()
            raw = path.read_bytes()
            current_hash = hashlib.sha256(raw).hexdigest()
            current_hashes[relative_path] = current_hash
        except (OSError, ValueError):
            # Missing files are handled by stale-file reconciliation.  Paths
            # outside the repository cannot be represented as relative update
            # inputs and are left to that reconciliation path as well.
            continue
        if b"\x00" not in raw[:8192]:
            text_files.add(stored_path)
        if current_hash != stored_hash:
            mismatched_files.append(relative_path)

    return mismatched_files, current_hashes, text_files


def _get_svn_changed_files(
    repo_root: Path,
    rev_range: str | None = None,
    *,
    timeout: float | None = None,
    require_vcs: bool = False,
) -> list[str]:
    """Return changed files in an SVN working copy.

    When *rev_range* is given (e.g. ``"r100:HEAD"``), ``svn diff --summarize``
    is used to list files changed between those revisions.  Otherwise
    ``svn status`` reports working-copy modifications.

    *timeout* is the per-subprocess budget; ``None`` uses ``CRG_GIT_TIMEOUT``.

    *require_vcs* has the same meaning as in :func:`get_changed_files`: an
    ``svn`` that cannot be run is raised rather than reported as "nothing
    changed".
    """
    if timeout is None:
        timeout = _GIT_TIMEOUT
    try:
        if rev_range:
            result = subprocess.run(
                ["svn", "diff", "--summarize", "--non-interactive", "-r", rev_range],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                cwd=str(repo_root), timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
            if result.returncode != 0:
                logger.warning("svn diff --summarize failed (rc=%d): %s",
                               result.returncode, result.stderr[:200])
                return []
            files = []
            for line in result.stdout.splitlines():
                # Format: "MM      path/to/file"  (the file, its properties,
                # six spaces). A blank first column is a property change only.
                if len(line) > 8 and line[0] in ("M", "A", "D"):
                    files.append(line[8:].strip())
            return files
        else:
            result = subprocess.run(
                ["svn", "status", "--non-interactive"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                cwd=str(repo_root), timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
            files = []
            for line in result.stdout.splitlines():
                if len(line) < 2:
                    continue
                status_char = line[0]
                # M=modified, A=added, D=deleted, R=replaced, C=conflicted
                if status_char in ("M", "A", "D", "R", "C"):
                    # SVN status: 8 fixed-width columns then the path
                    path = line[8:].strip() if len(line) > 8 else line[1:].strip()
                    files.append(path)
            return files
    except (OSError, subprocess.TimeoutExpired) as exc:
        if require_vcs:
            raise _vcs_unavailable("svn", exc, timeout=timeout) from exc
        return []
    except UnicodeDecodeError:
        return []


def _utf8_paths(paths: Iterable[str]) -> list[str]:
    """Drop names that are not valid UTF-8: SQLite raises on any lookup of one.

    ``os.fsdecode`` keeps such a name as surrogate escapes, and these lists go
    straight into graph queries from ``update`` and the review tools.
    """
    kept = []
    for path in paths:
        try:
            path.encode("utf-8")
        except UnicodeEncodeError:
            logger.debug("Skipping path that is not UTF-8: %r", path[:120])
            continue
        kept.append(path)
    return kept


def get_staged_and_unstaged(
    repo_root: Path,
    *,
    timeout: float | None = None,
    require_vcs: bool = False,
) -> list[str]:
    """Get all modified files (staged + unstaged + untracked).

    ``--untracked-files=all`` is deliberate and load-bearing, not a default
    nobody chose. It is what makes a brand-new, never-committed directory
    report the files inside it. Git's cheaper ``normal`` mode collapses such a
    directory to a single ``dir/`` record, which is not a path any caller can
    open, so scoping the walk down would delete the first commit of every new
    feature package from every review. See the note in
    :func:`discover_review_changes`.

    Args:
        repo_root: Repository root directory.
        timeout: Seconds allowed for the subprocess. ``None`` (default) uses
            the general ``CRG_GIT_TIMEOUT`` budget; the change-discovery chain
            passes the shorter :func:`discovery_timeout` instead.
        require_vcs: Raise
            :class:`~code_review_graph.errors.ChangeDiscoveryError` when git
            cannot be run or overruns *timeout*, instead of returning ``[]``.
            A caller whose answer is an all-clear must pass this.
    """
    if timeout is None:
        timeout = _GIT_TIMEOUT
    if detect_vcs(repo_root) == "svn":
        return _get_svn_changed_files(
            repo_root, timeout=timeout, require_vcs=require_vcs,
        )
    try:
        result = run_git(
            [
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--",
                ".",
            ],
            capture_output=True,
            cwd=str(repo_root),
            timeout=timeout,
        )
        if result.returncode != 0:
            logger.warning("git status failed while discovering working-tree files")
            return []
        files: list[str] = []
        untracked: set[str] = set()
        prefix = _git_worktree_prefix(repo_root)
        prefix_with_separator = f"{prefix}/" if prefix else ""
        records = result.stdout.split(b"\0")
        index = 0
        while index < len(records):
            record = records[index]
            if len(record) > 3:
                status = record[:2]
                path = os.fsdecode(record[3:])
                if not prefix or path.startswith(prefix_with_separator):
                    path = path[len(prefix_with_separator):] if prefix else path
                    files.append(path)
                    if status == b"??":
                        untracked.add(path)
                # With porcelain -z, a rename/copy record stores the
                # destination first and its source in the following record.
                if b"R" in status or b"C" in status:
                    index += 1
            index += 1
        if untracked:
            kept = set(_without_install_files(repo_root, sorted(untracked)))
            files = [path for path in files if path not in untracked or path in kept]
        return _utf8_paths(files)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if require_vcs:
            raise _vcs_unavailable("git", exc, timeout=timeout) from exc
        return []


#: The base every review tool and ``detect-changes`` uses when none is given.
DEFAULT_REVIEW_BASE = "HEAD~1"

ONE_COMMIT_NOTE = (
    "this repository has one commit; reviewing uncommitted and new files instead."
)
NO_COMMIT_NOTE = (
    "this repository has no commits yet; reviewing uncommitted and new files instead."
)
SHALLOW_CLONE_NOTE = (
    "HEAD~1 is not in this shallow clone; reviewing uncommitted and new files "
    "instead. Run `git fetch --deepen=1` to review the last commit."
)


def _git_is_shallow(repo_root: Path, timeout: float) -> bool:
    """Return whether this clone was cut short, as CI checkouts often are.

    Git before 2.15 does not know the option and echoes it back, which reads
    as "not shallow", the same answer as before this check existed.
    """
    try:
        result = run_git(
            ["rev-parse", "--is-shallow-repository"],
            capture_output=True,
            cwd=str(repo_root),
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _vcs_unavailable("git", exc, timeout=timeout) from exc
    return result.returncode == 0 and result.stdout.strip() == b"true"


def _git_commit_known(repo_root: Path, ref: str, timeout: float) -> bool | None:
    """Return whether Git knows *ref* as a commit, or None when it cannot say.

    ``rev-parse --verify --quiet`` exits 1 for an unknown name and 128 when
    the folder is not a repository at all. Only the first is an answer.
    """
    try:
        result = run_git(
            ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
            cwd=str(repo_root),
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _vcs_unavailable("git", exc, timeout=timeout) from exc
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def _empty_tree(repo_root: Path, timeout: float) -> str:
    """Return the id of the empty tree in this repository's hash format."""
    try:
        result = run_git(
            ["hash-object", "-t", "tree", "--stdin"],
            capture_output=True,
            input=b"",
            cwd=str(repo_root),
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _vcs_unavailable("git", exc, timeout=timeout) from exc
    tree = result.stdout.decode("ascii", "replace").strip()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", tree):
        raise ChangeDiscoveryError(
            "could not determine the changes: git could not name an empty tree "
            f"(rc={result.returncode})."
        )
    return tree


def _usable_review_base(
    repo_root: Path,
    base: str,
    resolved_base: str,
    timeout: float,
    notes: list[str] | None,
) -> str:
    """Check a Git review base before it is diffed against.

    A base Git does not know used to fall through to ``git status``, so a
    typo in ``--base`` reviewed the working tree and exited 0. A base the
    caller chose is now an error that says what to do. The default
    ``HEAD~1`` is different: in a repository with one commit, or none, or a
    shallow clone that holds only HEAD, it does not resolve, so the review
    covers uncommitted and new files and *notes* says so in plain words.
    """
    if detect_vcs(repo_root) != "git":
        return resolved_base
    unknown = ChangeDiscoveryError(
        f"base {base!r} is not a known revision. Check it with "
        "`git branch -a`, or run `git fetch origin <branch>` in a "
        "shallow clone."
    )
    sides = [side for side in re.split(r"\.{2,3}", resolved_base) if side]
    if not sides or any(side.startswith("-") for side in sides):
        raise unknown
    for side in sides:
        known = _git_commit_known(repo_root, side, timeout)
        if known is None:
            # Not a repository Git can read; the diff reports that itself.
            return resolved_base
        if known:
            continue
        if base != DEFAULT_REVIEW_BASE:
            raise unknown
        if _git_commit_known(repo_root, "HEAD", timeout):
            if notes is not None:
                shallow = _git_is_shallow(repo_root, timeout)
                notes.append(SHALLOW_CLONE_NOTE if shallow else ONE_COMMIT_NOTE)
            return "HEAD"
        if notes is not None:
            notes.append(NO_COMMIT_NOTE)
        return _empty_tree(repo_root, timeout)
    return resolved_base


def discover_review_changes(
    repo_root: Path,
    base: str = DEFAULT_REVIEW_BASE,
    *,
    notes: list[str] | None = None,
) -> tuple[list[str], str]:
    """Discover the files under review, on the short discovery budget.

    This is the chain every review-shaped tool and command runs when the
    caller did not name ``changed_files`` itself: resolve the base, diff
    against it, and fall back to the working tree when that diff is empty.

    Two things make it different from calling the three functions directly,
    and both exist because this chain runs inside an MCP tool call that a
    client will abandon at its own request ceiling (#262):

    * every subprocess gets :func:`discovery_timeout` rather than the
      30-second ``CRG_GIT_TIMEOUT`` that build, update and watch need, so the
      worst case for the whole chain is seconds rather than two minutes;
    * every subprocess runs with ``require_vcs=True``, so exhausting that
      budget raises :class:`~code_review_graph.errors.ChangeDiscoveryError`.

    The second is what licenses the first. Shortening a budget whose timeout
    path returns ``[]`` would not have made this chain safer -- it would have
    made #913's false all-clear several times easier to hit, and extended it
    to the base resolution, where a timed-out merge base silently degrades a
    three-dot diff into a two-dot one and scopes the review to the wrong
    commits. Timing out is a failure, and it is now reported as one: callers
    turn the error into ``status: error`` naming
    ``CRG_DISCOVERY_TIMEOUT``, which a user can act on, instead of an
    all-clear they cannot tell from a clean tree.

    Note what this chain deliberately does *not* do: scope down the untracked
    walk. ``git status --untracked-files=normal`` is much cheaper on a large
    tree, and it was tried, but it collapses a wholly-untracked directory to
    one ``dir/`` record -- so the first commit of a new package disappears
    from every review tool with ``status: ok`` and no warning. Being slow is a
    bug; confidently reviewing nothing is a worse one. The budget above bounds
    the walk instead, and reports it when it does.

    Args:
        repo_root: Repository root directory.
        base: The ref to review against. The default, ``HEAD~1``, cannot
            resolve in a repository with one commit or none; the review then
            covers uncommitted and new files instead.
        notes: When given, plain sentences for the user are appended to it,
            such as the one saying the default base was replaced.

    Returns:
        ``(changed_files, resolved_base)``. The resolved base is returned
        because callers need the same ref afterwards, for diff hunks and risk
        scoring, and resolving it twice would spend the budget twice.

    Raises:
        ChangeDiscoveryError: git could not be run, overran the discovery
            budget, or does not know a base the caller chose. Never raised
            for a repository that simply has no changes.
    """
    budget = discovery_timeout()
    resolved_base = resolve_review_base(
        repo_root, base, timeout=budget, require_vcs=True,
    )
    resolved_base = _usable_review_base(repo_root, base, resolved_base, budget, notes)
    changed = get_changed_files(
        repo_root, resolved_base, timeout=budget, require_vcs=True,
    )
    if not changed:
        changed = get_staged_and_unstaged(
            repo_root, timeout=budget, require_vcs=True,
        )
    return changed, resolved_base


#: More files than this between the graph's commit and HEAD is answered
#: "not current" without reading them: an update is the cheaper answer.
_FRESHNESS_FILE_LIMIT = 200


def graph_holds_commits(
    repo_root: Path,
    store: GraphStore,
    built_at: str,
    *,
    timeout: float | None = None,
) -> bool:
    """Return True when the graph already holds every file changed since *built_at*.

    The pre-commit hook updates the graph before Git makes the commit, so the
    graph records the parent commit while already holding the committed
    files. Comparing commit ids alone then calls the graph stale after every
    hooked commit. This looks at the files instead: each file that differs
    between *built_at* and ``HEAD`` must have the same SHA-256 in the graph
    as on disk, a deleted file must be gone from the graph, and a file the
    graph does not hold must be one a build would leave out too.

    Any doubt -- git failing, too many files, a file that cannot be read --
    answers False, which keeps the old "update first" advice.
    """
    return files_hold_commits(repo_root, store.get_file_hashes, built_at, timeout=timeout)


def files_hold_commits(
    repo_root: Path,
    file_hashes: Callable[[], dict[str, str]],
    built_at: str,
    *,
    timeout: float | None = None,
) -> bool:
    """:func:`graph_holds_commits` for a caller that reads the graph itself.

    ``file_hashes`` returns the graph's ``{file path: SHA-256}`` for File
    nodes, keyed as :meth:`GraphStore.get_file_hashes` keys them. It is
    called only once Git has listed the changed files. ``doctor`` uses this
    with its own read-only connection.
    """
    if timeout is None:
        timeout = discovery_timeout()
    if not built_at or built_at.startswith("-") or not _SAFE_GIT_REF.fullmatch(built_at):
        return False
    repo_root = _canonical_repo_root(repo_root)
    try:
        result = run_git(
            ["diff", "--relative", "--name-status", "-z", built_at, "HEAD", "--", "."],
            capture_output=True,
            cwd=str(repo_root),
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("git diff failed while checking graph freshness", exc_info=True)
        return False
    if result.returncode != 0:
        return False
    changed = _decode_name_status_paths(result.stdout)
    if len(changed) > _FRESHNESS_FILE_LIMIT:
        return False

    stored_hashes = file_hashes()
    parser: CodeParser | None = None
    ignore_patterns: list[str] | None = None
    for rel_path in changed:
        full_path = repo_root / rel_path
        stored_hash = stored_hashes.get(normalize_file_path(full_path))
        if stored_hash is not None:
            try:
                current = hashlib.sha256(full_path.read_bytes()).hexdigest()
            except OSError:
                return False
            if current != stored_hash:
                return False
            continue
        if not os.path.lexists(full_path):
            continue
        if parser is None:
            parser = _get_code_parser_cls()(repo_root)
            ignore_patterns = _load_ignore_patterns(repo_root)
        if _keep_candidate(repo_root, rel_path, ignore_patterns or [], parser):
            # A file a build would hold, and the graph does not.
            return False
    return True


def get_all_tracked_files(
    repo_root: Path,
    recurse_submodules: bool | None = None,
    *,
    require_vcs: bool = False,
) -> list[str]:
    """Get all files tracked by git or svn.

    Args:
        repo_root: Repository root directory.
        recurse_submodules: If True, pass ``--recurse-submodules`` to
            ``git ls-files`` so that files inside git submodules are
            included.  When *None* (default), falls back to the
            ``CRG_RECURSE_SUBMODULES`` environment variable.
            (Ignored for SVN working copies.)
        require_vcs: Raise :class:`~code_review_graph.errors.ChangeDiscoveryError`
            when Git gives no answer, instead of returning ``[]``.
    """
    if detect_vcs(repo_root) == "svn":
        return _get_svn_all_tracked_files(repo_root)

    if recurse_submodules is None:
        recurse_submodules = _RECURSE_SUBMODULES

    # -z is required, not a nicety: without it core.quotePath (on by
    # default) makes git C-quote any path holding a non-ASCII or control
    # byte, so `git ls-files` answers `"src/caf\303\251.py"` — quotes,
    # backslashes and all — and every such file is silently dropped from the
    # inventory because that spelling does not exist on disk. With -z the
    # paths arrive raw and NUL-separated, and a newline in a path is no
    # longer a record separator either.
    cmd = ["ls-files", "-z"]
    if recurse_submodules:
        cmd.append("--recurse-submodules")

    try:
        result = run_git(
            cmd,
            capture_output=True,
            text=True, encoding='utf-8', errors='replace',
            cwd=str(repo_root),
            timeout=_GIT_TIMEOUT,
        )
        if require_vcs and result.returncode != 0:
            raise ChangeDiscoveryError(
                f"git ls-files failed while listing tracked files (rc={result.returncode})"
            )
        return [f for f in result.stdout.split("\0") if f]
    except (FileNotFoundError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
        if require_vcs:
            raise _vcs_unavailable("git", exc) from exc
        return []


#: Where ``install`` lists the files it wrote inside the repository, as
#: ``{"version": 1, "files": ["<repo-relative POSIX path>", ...]}``.
INSTALL_MANIFEST = PurePosixPath(".code-review-graph", "install-manifest.json")


def install_manifest_paths(repo_root: Path) -> frozenset[str]:
    """Return the repository paths ``install`` says it wrote.

    Build and change discovery leave these out while Git does not track
    them, so an install's own ``.mcp.json``, hook scripts and instruction
    files neither enter the graph nor fill the first review. Once the user
    commits one, Git tracks it and it is treated like any other file.

    No manifest, or one this release cannot read, means nothing is left out.
    """
    path = Path(repo_root) / INSTALL_MANIFEST
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return frozenset()
    except OSError as exc:
        logger.warning("Could not read %s: %s", path, exc)
        return frozenset()
    try:
        data = json.loads(raw)
    except ValueError as exc:
        logger.warning("Ignoring %s: not valid JSON (%s)", path, exc)
        return frozenset()
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or data.get("version") != 1:
        logger.warning("Ignoring %s: not a version 1 install manifest", path)
        return frozenset()
    return frozenset(
        str(PurePosixPath(entry)) for entry in files if isinstance(entry, str) and entry
    )


def _without_install_files(repo_root: Path, untracked: list[str]) -> list[str]:
    """Drop the files ``install`` wrote from a list Git calls untracked."""
    if not untracked:
        return untracked
    installed = install_manifest_paths(repo_root)
    if not installed:
        return untracked
    return [path for path in untracked if PurePosixPath(path).as_posix() not in installed]


def _get_untracked_files(
    repo_root: Path,
    *,
    timeout: float | None = None,
    require_vcs: bool = False,
) -> list[str]:
    """Return Git's untracked, non-ignored files using NUL-delimited paths.

    Files the install manifest lists are left out: see
    :func:`install_manifest_paths`.
    """
    if timeout is None:
        timeout = _GIT_TIMEOUT
    try:
        result = run_git(
            ["ls-files", "--others", "--exclude-standard", "-z"],
            capture_output=True,
            cwd=str(repo_root),
            timeout=timeout,
        )
        if result.returncode != 0:
            logger.warning("git ls-files failed while discovering untracked files")
            if require_vcs:
                raise ChangeDiscoveryError(
                    "git ls-files failed while discovering untracked files "
                    f"(rc={result.returncode})"
                )
            return []
        return _without_install_files(
            repo_root,
            _utf8_paths(os.fsdecode(path) for path in result.stdout.split(b"\0") if path),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if require_vcs:
            raise _vcs_unavailable("git", exc, timeout=timeout) from exc
        return []


def _get_svn_all_tracked_files(repo_root: Path) -> list[str]:
    """Return SVN-versioned files by walking the working copy.

    Uses ``svn list -R`` to get the server-side file list, falling back to
    a filesystem walk (which is also the fallback in :func:`collect_all_files`).
    """
    try:
        result = subprocess.run(
            ["svn", "list", "--recursive", "--non-interactive"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(repo_root), timeout=60,  # svn list queries the server
            stdin=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            # svn list returns paths relative to the WC URL; directories end with "/"
            files = [
                f.strip()
                for f in result.stdout.splitlines()
                if f.strip() and not f.strip().endswith("/")
            ]
            if files:
                return files
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    # Fallback: let collect_all_files do a filesystem walk
    return []


#: Opt-in switch for following symlinked folders (#269), inside the repository
#: or outside it. Off unless set to ``1``, ``true``, ``yes`` or ``on``. The CLI flag
#: ``--follow-symlinks`` / ``--no-follow-symlinks`` overrides it for one run.
FOLLOW_SYMLINKS_ENV = "CRG_FOLLOW_SYMLINKS"

# Graph files that are in the graph only because a followed symlinked folder
# reached them, as a JSON list of stored paths. An update compares it with
# what the links reach now, so a file drops out when its link goes away (or
# the option is turned off), the same way a full build would leave it out.
_FOLLOWED_FILES_KEY = "symlink_followed_files"
# Followed folders outside the repository, real path to in-repo path, so
# edges the parser resolved to the real path can be pointed back in.
_FOLLOWED_DIRS_KEY = "symlink_followed_dirs"


def follow_symlinks_enabled(explicit: bool | None = None) -> bool:
    """Return whether symlinked folders are followed.

    *explicit* (the CLI flag) wins when given; otherwise ``CRG_FOLLOW_SYMLINKS``
    decides. It is read on every call so tests and long-lived processes see
    the value in force when the work starts.
    """
    if explicit is not None:
        return bool(explicit)
    return os.environ.get(FOLLOW_SYMLINKS_ENV, "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _inventory_candidates(
    repo_root: Path,
    recurse_submodules: bool | None = None,
) -> list[str]:
    """Return the repository-relative paths a build considers, unfiltered.

    Git's tracked files plus its untracked, non-ignored files; SVN's versioned
    files; or, when neither answers, a walk of the directory. Symlinks are
    listed as entries of their own (Git never looks inside a symlinked
    folder), which is how followed folders are found.
    """
    # Prefer Git's tracked-file inventory, augmented with untracked files so
    # a full build and an incremental update see the same source tree.
    vcs = detect_vcs(repo_root)
    tracked = get_all_tracked_files(repo_root, recurse_submodules) if vcs != "none" else []
    if vcs == "git":
        candidates = list(dict.fromkeys([*tracked, *_get_untracked_files(repo_root)]))
    else:
        candidates = tracked
    if not candidates:
        # Fallback: walk the directory. ``os.walk`` (default
        # ``followlinks=False``) never descends into symlinked folders; keep
        # symlinked directories in ``candidates`` so followed-folder
        # discovery can still find them. No VCS tracks
        # anything here, so the files ``install`` wrote are left out just as
        # Git's untracked ones are.
        installed = install_manifest_paths(repo_root)
        candidates = []
        for dirpath, dirnames, filenames in os.walk(repo_root):
            dir_path = Path(dirpath)
            for name in dirnames:
                entry = dir_path / name
                if entry.is_symlink():
                    rel = entry.relative_to(repo_root)
                    if rel.as_posix() not in installed:
                        candidates.append(str(rel))
            for name in filenames:
                entry = dir_path / name
                rel = entry.relative_to(repo_root)
                if rel.as_posix() not in installed:
                    candidates.append(str(rel))
    return candidates


def _keep_candidate(
    repo_root: Path,
    rel_path: str,
    ignore_patterns: list[str],
    parser: CodeParser,
    no_parser: Counter[str] | None = None,
) -> bool:
    """Return whether one inventory path is a file the graph should hold.

    *no_parser*, when given, counts the source-like files left out only
    because no parser reads them, by extension, for the build summary. The
    check is the one made here anyway, so counting reads nothing more.
    """
    if _should_ignore(rel_path, ignore_patterns):
        return False
    # Skip paths that would exceed OS filename limits (macOS: 255 bytes
    # per component, ~1024 total; Windows: 260 total).
    try:
        # ``os.fsdecode`` preserves undecodable POSIX filename bytes as
        # surrogate escapes. Graph paths are stored as UTF-8, so reject
        # those before the component-length checks call ``encode()``.
        rel_path.encode("utf-8")
        full_path = repo_root / rel_path
    except (OSError, UnicodeEncodeError, ValueError):
        logger.debug("Skipping path that cannot be represented safely")
        return False
    if len(str(full_path)) > 1000 or any(len(p.encode()) > 255 for p in full_path.parts):
        logger.debug("Skipping overlong path: %s", rel_path[:120])
        return False
    try:
        if full_path.is_symlink():
            # Probe the target with ``os.stat`` so Python 3.14 (where
            # ``Path.is_file()`` returns False instead of raising
            # ``PermissionError``) logs the same warning as 3.11-3.13, while
            # readable and dangling links stay quiet.
            try:
                os.stat(full_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("Skipping inaccessible path %s: %s", rel_path, exc)
            return False
        if not full_path.is_file():
            return False
    except OSError as exc:
        logger.warning("Skipping inaccessible path %s: %s", rel_path, exc)
        return False
    if parser.detect_language(full_path) is None:
        if no_parser is not None:
            count_no_parser(no_parser, full_path.suffix)
        return False
    if _is_binary(full_path):
        return False
    return True


_reported_links: set[tuple[str, str]] = set()


def _report_once(root: Path, key: str, level: int, message: str, *args: object) -> None:
    """Log *message* at *level* the first time in this process, then at debug.

    A watcher walks the followed folders again whenever a link changes, and
    the same line on every walk would bury everything else in the log.
    """
    marker = (str(root), key)
    if marker in _reported_links:
        level = logging.DEBUG
    _reported_links.add(marker)
    logger.log(level, message, *args)


def _max_followed_files() -> int:
    """How many files may be reached through symlinked folders in one walk."""
    return max(1, env_int("CRG_MAX_FOLLOWED_FILES", 10_000))


def _is_junction(entry: os.DirEntry) -> bool:
    """Whether *entry* is a Windows junction, which can point anywhere.

    ``DirEntry.is_junction`` only exists from Python 3.12; before that a
    folder whose real path is not its own path is treated the same way.
    """
    if os.name != "nt":
        return False
    is_junction = getattr(entry, "is_junction", None)
    if is_junction is not None:
        return bool(is_junction())
    return os.path.normcase(os.path.realpath(entry.path)) != os.path.normcase(
        os.path.abspath(entry.path)
    )


class _FollowedTree(NamedTuple):
    """What following the symlinked folders found (#269)."""

    #: Files reached, each under a path inside the repository: its real path
    #: when the file lives inside the repository, else the path through the
    #: link. Never a path outside the repository.
    files: list[str]
    #: The symlinked folders followed, as repository-relative paths.
    links: list[str]
    #: Real path of each followed folder outside the repository, mapped to
    #: the repository-relative path its files are stored under.
    outside: dict[str, str]
    #: Followed folders inside the repository, as repository-relative real
    #: paths. A file made there is in the graph only through a link.
    inside: list[str]


def _walk_symlinked_dirs(
    repo_root: Path,
    candidates: Iterable[str],
    ignore_patterns: list[str],
) -> _FollowedTree:
    """Follow the symlinked folders among *candidates* (#269).

    A link to a folder inside the repository lists that folder under its
    real path, so a file reached by a link and directly has one path. A link
    to a folder outside the repository lists it under the link's own path:
    the outside real path is never stored.

    A link is not followed when its own path is ignored, when its target is
    an ignored folder of the repository, or when it points at a folder that
    holds it or holds the repository (a cycle). Below a link, an ignore rule
    applies to the path through the link as well as the stored path. Each real folder is listed
    at most once, by device and inode, so links that point at each other
    cannot loop. At most ``CRG_MAX_FOLLOWED_FILES`` new files are taken, and
    the log says when that cap cuts the walk short. Symlinked files are
    never followed.
    """
    root = Path(repo_root).resolve()
    listed_names = {normalize_file_path(candidate) for candidate in candidates}
    limit = _max_followed_files()
    files: list[str] = []
    links: list[str] = []
    outside: dict[str, str] = {}
    inside_dirs: list[str] = []
    seen_links: set[str] = set()
    listed: set[tuple[int, int]] = set()
    taken = 0
    # Each link as (path on disk, path through the links that reached it).
    pending = deque(
        (path, path)
        for path in sorted(
            normalize_file_path(candidate)
            for candidate in listed_names
            if os.path.islink(repo_root / candidate)
        )
    )

    def _ignored(logical: str, via: str) -> bool:
        return _should_ignore(logical, ignore_patterns) or (
            via != logical and _should_ignore(via, ignore_patterns)
        )

    def _list(directory: Path, logical: str, via: str) -> bool:
        """List one followed folder; return False once the cap is reached."""
        nonlocal taken
        stack = [(directory, logical, via)]
        while stack:
            current, current_logical, current_via = stack.pop()
            try:
                info = current.stat()
                if (info.st_dev, info.st_ino) in listed:
                    continue
                listed.add((info.st_dev, info.st_ino))
                with os.scandir(current) as scan:
                    entries = sorted(scan, key=lambda entry: entry.name)
            except OSError as exc:
                logger.debug("Cannot list %s: %s", current, exc)
                continue
            folders: list[tuple[Path, str, str]] = []
            for entry in entries:
                entry_logical = f"{current_logical}/{entry.name}"
                entry_via = f"{current_via}/{entry.name}"
                try:
                    if entry.is_symlink() or _is_junction(entry):
                        # A link inside a followed folder gets the same checks.
                        pending.append((entry_logical, entry_via))
                    elif entry.is_dir(follow_symlinks=False):
                        if not _ignored(entry_logical, entry_via):
                            folders.append((Path(entry.path), entry_logical, entry_via))
                    elif entry.is_file(follow_symlinks=False):
                        if _ignored(entry_logical, entry_via):
                            continue
                        files.append(entry_logical)
                        if entry_logical not in listed_names:
                            taken += 1
                            if taken >= limit:
                                return False
                except OSError:  # pragma: no cover - vanished mid-scan
                    continue
            stack.extend(reversed(folders))
        return True

    capped = False
    while pending and not capped:
        link_rel, link_via = pending.popleft()
        if link_rel in seen_links:
            continue
        seen_links.add(link_rel)
        if _ignored(link_rel, link_via):
            continue
        link = root / link_rel
        target = Path(os.path.realpath(link))
        try:
            if not target.is_dir():
                # A symlinked file, or a broken link: neither is followed.
                continue
            info = target.stat()
        except OSError:
            continue
        holder = Path(os.path.realpath(link.parent))
        if target == holder or target in holder.parents:
            _report_once(
                root, link_rel, logging.INFO,
                "Not following %s: it points at a folder that holds it", link_rel,
            )
            continue
        if target == root or target in root.parents:
            _report_once(
                root, link_rel, logging.INFO,
                "Not following %s: it points at a folder that holds the repository",
                link_rel,
            )
            continue
        try:
            # Inside the repository: its files keep their own path.
            logical = target.relative_to(root).as_posix()
            inside = True
        except ValueError:
            # Outside: its files take the in-repo path of the link.
            logical = link_rel
            inside = False
        if inside and _should_ignore(logical, ignore_patterns):
            continue
        links.append(link_rel)
        if (info.st_dev, info.st_ino) in listed:
            continue
        if inside:
            inside_dirs.append(logical)
        else:
            outside[normalize_file_path(target)] = link_rel
        if not _list(target, logical, link_via):
            capped = True
    if capped:
        _report_once(
            root, "\0cap", logging.WARNING,
            "Stopped following symlinked folders after %d files "
            "(CRG_MAX_FOLLOWED_FILES); files past that point are left out of the graph",
            limit,
        )
    return _FollowedTree(files, links, outside, inside_dirs)


def _path_key(rel_path: str) -> str:
    """Spelling-blind key: case and Unicode form differ on some disks."""
    return unicodedata.normalize("NFC", rel_path).casefold()


def _followed_extra_files(
    repo_root: Path,
    candidates: list[str],
    ignore_patterns: list[str],
    parser: CodeParser,
) -> tuple[list[str], _FollowedTree]:
    """Return the parseable files only symlinked folders reach, and the walk.

    A file the inventory already lists, or one already taken under another
    spelling or another link, is left out, so each file is stored once.
    """
    listed = {normalize_file_path(candidate) for candidate in candidates}
    by_key: dict[str, list[str]] = {}
    for candidate in listed:
        by_key.setdefault(_path_key(candidate), []).append(candidate)
    tree = _walk_symlinked_dirs(repo_root, candidates, ignore_patterns)
    extra: list[str] = []
    taken: set[tuple[int, int]] = set()
    for rel_path in sorted(set(tree.files)):
        if rel_path in listed:
            continue
        full_path = repo_root / rel_path
        try:
            if any(
                os.path.samefile(full_path, repo_root / other)
                for other in by_key.get(_path_key(rel_path), [])
            ):
                continue
            info = full_path.stat()
        except OSError:
            continue
        if (info.st_dev, info.st_ino) in taken:
            continue
        if not _keep_candidate(repo_root, rel_path, ignore_patterns, parser):
            continue
        taken.add((info.st_dev, info.st_ino))
        extra.append(rel_path)
    return extra, tree


def _followed_tree(repo_root: Path, ignore_patterns: list[str]) -> _FollowedTree:
    """Walk the symlinked folders of the repository as a build would."""
    return _walk_symlinked_dirs(repo_root, _inventory_candidates(repo_root), ignore_patterns)


def _outermost(paths: Iterable[str]) -> set[str]:
    """Drop every path that sits inside another one of *paths*."""
    kept: list[str] = []
    for path in sorted(set(paths), key=len):
        if not any(path == other or path.startswith(other.rstrip("/") + "/") for other in kept):
            kept.append(path)
    return set(kept)


def _collect_files(
    repo_root: Path,
    recurse_submodules: bool | None = None,
    follow_symlinks: bool | None = None,
    no_parser: Counter[str] | None = None,
) -> tuple[list[str], list[str], dict[str, str]]:
    """Return ``(files, followed, outside)``: the inventory, the part of it
    that is there only because a symlinked folder was followed, and the
    followed folders outside the repository (real path to in-repo path).

    *no_parser* is as for :func:`_keep_candidate`, over the inventory."""
    ignore_patterns = _load_ignore_patterns(repo_root)
    parser = _get_code_parser_cls()(repo_root)
    candidates = _inventory_candidates(repo_root, recurse_submodules)
    files = [
        rel_path
        for rel_path in candidates
        if _keep_candidate(repo_root, rel_path, ignore_patterns, parser, no_parser)
    ]
    if not follow_symlinks_enabled(follow_symlinks):
        return files, [], {}
    followed, tree = _followed_extra_files(repo_root, candidates, ignore_patterns, parser)
    return files + followed, followed, tree.outside


def collect_all_files(
    repo_root: Path,
    recurse_submodules: bool | None = None,
    follow_symlinks: bool | None = None,
) -> list[str]:
    """Collect all parseable files in the repo, respecting ignore patterns.

    Args:
        repo_root: Repository root directory.
        recurse_submodules: If True, include files from git submodules.
            When *None*, falls back to ``CRG_RECURSE_SUBMODULES`` env var.
        follow_symlinks: If True, also collect files in symlinked folders,
            under paths inside the repository. When *None*, falls back to
            ``CRG_FOLLOW_SYMLINKS``. Default: off.
    """
    return _collect_files(repo_root, recurse_submodules, follow_symlinks)[0]


def _load_followed_files(store: GraphStore) -> set[str]:
    """Stored paths a followed symlinked folder put in the graph."""
    raw = store.get_metadata(_FOLLOWED_FILES_KEY)
    if not raw or not isinstance(raw, str):
        return set()
    try:
        value = json.loads(raw)
    except ValueError:
        logger.warning("Ignoring unreadable %s metadata", _FOLLOWED_FILES_KEY)
        return set()
    if not isinstance(value, list):
        return set()
    return {path for path in value if isinstance(path, str)}


def followed_files(store: GraphStore) -> set[str]:
    """Stored paths the graph reached through a followed symlinked folder.

    Tools that read a file back pass this to :func:`path_within_repo`, so a
    file behind a link the user asked to follow is read through its in-repo
    path while every other path outside the repository is still refused.
    """
    return _load_followed_files(store)


def _load_followed_dirs(store: GraphStore) -> dict[str, str]:
    """Followed folders outside the repository: real path to in-repo path."""
    raw = store.get_metadata(_FOLLOWED_DIRS_KEY)
    if not raw or not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        logger.warning("Ignoring unreadable %s metadata", _FOLLOWED_DIRS_KEY)
        return {}
    if not isinstance(value, dict):
        return {}
    return {
        real: logical for real, logical in value.items()
        if isinstance(real, str) and isinstance(logical, str)
    }


def _store_followed(store: GraphStore, paths: set[str], dirs: dict[str, str]) -> None:
    """Record what followed symlinked folders put in the graph.

    Nothing is written for a graph that never used the option.
    """
    if store.get_metadata(_FOLLOWED_FILES_KEY) is not None or paths:
        if _load_followed_files(store) != paths or store.get_metadata(_FOLLOWED_FILES_KEY) is None:
            store.set_metadata(_FOLLOWED_FILES_KEY, json.dumps(sorted(paths)))
    if store.get_metadata(_FOLLOWED_DIRS_KEY) is not None or dirs:
        if _load_followed_dirs(store) != dirs or store.get_metadata(_FOLLOWED_DIRS_KEY) is None:
            store.set_metadata(_FOLLOWED_DIRS_KEY, json.dumps(dirs, sort_keys=True))


def _relink_prefixes(repo_root: Path, dirs: dict[str, str]) -> list[tuple[str, str]]:
    """``(real prefix, in-repo prefix)`` pairs, longest real prefix first."""
    return sorted(
        (
            (real.rstrip("/") + "/", normalize_file_path(Path(repo_root) / logical) + "/")
            for real, logical in dirs.items()
        ),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )


def _relinked(value: str, prefixes: list[tuple[str, str]]) -> str:
    for real, logical in prefixes:
        if value.startswith(real):
            return logical + value[len(real):]
        if value == real[:-1]:
            return logical[:-1]
    return value


def _relink_edges(edges: list, repo_root: Path, dirs: dict[str, str]) -> None:
    """Point edges at the in-repo path of files behind a followed link.

    Import resolution resolves symlinks, so an import between two files in a
    linked folder outside the repository would otherwise name the outside
    real path, which the graph never stores.
    """
    if not dirs:
        return
    prefixes = _relink_prefixes(repo_root, dirs)
    for edge in edges:
        edge.source = _relinked(edge.source, prefixes)
        edge.target = _relinked(edge.target, prefixes)


def _relink_stored_edges(store: GraphStore, repo_root: Path, dirs: dict[str, str]) -> None:
    """The same, for edges the post-build resolvers wrote."""
    for real, logical in _relink_prefixes(repo_root, dirs):
        store.relocate_edge_targets(real, logical)


def path_within_repo(
    repo_root: Path | str,
    path: Path | str,
    followed: Iterable[str] = (),
) -> bool:
    """Whether *path* may be read (or edited) as part of the repository.

    Its real path must lie inside the repository, or it must be one of the
    *followed* paths (see :func:`followed_files`): a file the graph reached
    through a symlinked folder the user asked to follow, read through its
    in-repo path. Any other path outside the repository is refused, whether
    it gets there with ``..`` or through a link nobody followed.
    """
    root = Path(repo_root).resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        candidate.resolve().relative_to(root)
        return True
    except (OSError, RuntimeError, ValueError):
        pass
    lexical = Path(os.path.normpath(candidate))
    try:
        lexical.relative_to(root)
    except ValueError:
        return False
    return normalize_file_path(lexical) in set(followed)


def _outside_or_below_symlink(repo_root: Path, rel_path: str) -> bool:
    """Whether *rel_path* leaves the repository or goes through a symlink."""
    candidate = Path(os.path.normpath(repo_root / rel_path))
    try:
        relative = candidate.relative_to(repo_root)
    except ValueError:
        return True
    current = repo_root
    for part in relative.parts[:-1]:
        current = current / part
        if os.path.islink(current):
            return True
    return False


def _followed_files_delta(
    repo_root: Path,
    store: GraphStore,
    follow: bool,
    ignore_patterns: list[str],
    parser: CodeParser,
) -> tuple[list[str], list[str], set[str] | None, dict[str, str]]:
    """Compare what symlinked folders reach now with what the graph holds.

    Returns ``(new, gone, record, outside)``: repository-relative files a
    followed folder reaches that the graph does not hold yet; stored paths
    that were in the graph only through a followed folder and no longer are
    (the link went, or the option is off), or that sit in a followed folder
    inside the repository where a build would not take them (the watcher
    indexes a new file by its own path, before any link rule is applied);
    the new record, or ``None`` when there is nothing to compare; and the
    followed folders outside the repository. A graph that never used the
    option costs nothing.
    """
    recorded = _load_followed_files(store)
    if not follow and not recorded:
        return [], [], None, {}
    candidates = _inventory_candidates(repo_root)
    if not candidates:
        # No inventory to compare with: leave the graph as it is.
        return [], [], None, _load_followed_dirs(store)
    listed = {normalize_file_path(repo_root / candidate) for candidate in candidates}
    followed: list[str] = []
    outside: dict[str, str] = {}
    inside: list[str] = []
    if follow:
        followed, tree = _followed_extra_files(repo_root, candidates, ignore_patterns, parser)
        outside = tree.outside
        inside = [normalize_file_path(repo_root / folder) + "/" for folder in tree.inside]
    record = {normalize_file_path(repo_root / rel_path) for rel_path in followed}
    stored = set(store.get_all_files())
    new = [
        rel_path for rel_path in followed
        if normalize_file_path(repo_root / rel_path) not in stored
    ]
    gone = sorted(
        path for path in stored
        if path not in record and path not in listed
        and (path in recorded or any(path.startswith(folder) for folder in inside))
    )
    return new, gone, record, outside


def _reconcile_stale_files(
    repo_root: Path,
    store: GraphStore,
    current_files: list[str] | None = None,
    *,
    known_text: set[str] | None = None,
    remove: bool = True,
) -> list[str]:
    """Remove graph files absent from the current parseable repository inventory.

    ``known_text`` holds stored spellings already read and found not binary in
    this update, so they are not read again just to repeat that check.

    When *remove* is False, only identify stale paths so callers can capture
    flow/community state before the permanent delete (#569).
    """
    stored_files = set(store.get_all_files())
    current_paths: set[str]
    if current_files is not None:
        current_paths = {
            normalize_file_path(repo_root / file_path) for file_path in current_files
        }
    else:
        ignore_patterns = _load_ignore_patterns(repo_root)
        parser = _get_code_parser_cls()(repo_root)
        current_paths = set()
        # A stored file below a folder that is now a link (out of the
        # repository, or not followed) is stale, and is not opened to find
        # out: the same rule ``incremental_update`` applies to changed files.
        followed = _load_followed_files(store)
        linked_parents: dict[str, bool] = {}
        for stored_file in stored_files:
            path = Path(stored_file)
            try:
                relative = str(path.relative_to(repo_root))
            except ValueError:
                continue
            parent = os.path.dirname(relative)
            if parent not in linked_parents:
                linked_parents[parent] = _outside_or_below_symlink(repo_root, relative)
            if linked_parents[parent] and stored_file not in followed:
                continue
            if (
                path.is_file()
                and not path.is_symlink()
                and not _should_ignore(relative, ignore_patterns)
                and parser.detect_language(path) is not None
                and (
                    (known_text is not None and stored_file in known_text)
                    or not _is_binary(path)
                )
            ):
                current_paths.add(stored_file)
    stale_files = sorted(stored_files - current_paths)
    if stale_files and remove:
        restore_csharp_references(store, stale_files)
        store.remove_files_permanently(stale_files, stored_paths=True)
    return stale_files


def _same_entry(path: Path, other: Path) -> bool:
    """Whether two paths name one file or folder. A link is not followed."""
    try:
        return os.path.samestat(os.lstat(path), os.lstat(other))
    except OSError:
        return False


def _files_git_leaves_out(
    repo_root: Path,
    files: Iterable[str],
    recurse_submodules: bool | None = None,
) -> dict[str, str | None]:
    """The *files* (relative paths, on disk) that a build would not take from Git.

    A build asks Git for its files: an ignored file that Git does not track is
    not part of the project, though it is still on disk. Git is asked once for
    all the files, and the slower look for untracked files is made only when
    its index does not hold every one.

    A disk that ignores letter case or accent form opens a file by names other
    than the one Git has, and a watcher stores the name the disk gives. A build
    takes the same file under Git's name, so each path comes with that name, or
    ``None`` when Git does not have the file at all.

    Nothing is left out when Git gives no answer, or lists nothing at all (a
    build then walks the folder). A file in a submodule stays: whoever built
    the graph may have asked for submodules, and an update cannot tell.
    """
    if detect_vcs(repo_root) != "git":
        return {}
    try:
        tracked = set(get_all_tracked_files(repo_root, recurse_submodules, require_vcs=True))
        left = set(files) - tracked
        if not left:
            return {}
        untracked = _get_untracked_files(repo_root, require_vcs=True)
    except ChangeDiscoveryError as exc:
        logger.warning("Leaving no file out of the graph: %s", exc)
        return {}
    listed = tracked.union(untracked)
    left -= listed
    if not listed or not left:
        return {}
    by_key: dict[str, list[str]] = {}
    for name in listed:
        by_key.setdefault(_path_key(name), []).append(name)

    def name_in_git(path: str) -> str | None:
        if path in listed:
            return path
        return next(
            (
                name for name in sorted(by_key.get(_path_key(path), ()))
                if _same_entry(repo_root / path, repo_root / name)
            ),
            None,
        )

    # Git lists a submodule, or a link to a folder, as one path.
    return {
        path: name_in_git(path) for path in left
        if not any(name_in_git(str(folder)) for folder in PurePosixPath(path).parents)
    }


def _assert_graph_matches_root(repo_root: Path, store: GraphStore) -> None:
    """Refuse an incremental reconciliation anchored to a different root.

    Authoritative File nodes identify the root a graph was built with. Every
    marker must be under the requested root: partial overlap can otherwise
    delete valid files in a parent or sibling repository (#909). Orphan-only
    databases have no File markers and retain the purge behavior from #861.
    """
    file_paths = store.get_file_marker_paths()
    if not file_paths:
        return
    prefix = normalize_file_path(repo_root)
    prefix = prefix if prefix.endswith("/") else prefix + "/"
    foreign_paths = [
        normalize_file_path(path) for path in file_paths
        if not normalize_file_path(path).startswith(prefix)
    ]
    if not foreign_paths:
        return
    sample = sorted(foreign_paths)[0]
    raise RuntimeError(
        f"the graph holds {len(foreign_paths)} file(s) such as {sample!r} outside "
        f"{str(repo_root)!r}; it was built with a different "
        "repository root. Rebuild it, or retry with the root it was built "
        "with, instead of reconciling every file away."
    )


#: How many markers the two filesystem probes below look at. They only have
#: to establish which root the graph is anchored to, and every marker in one
#: graph shares that root, so a handful is as conclusive as all of them.
_ROOT_PROBE_LIMIT = 25


def assert_graph_serves_root(repo_root: Path, store: GraphStore) -> None:
    """Refuse to *answer* from a graph built for a different repository.

    ``_assert_graph_matches_root`` guards the write side only: it runs during
    incremental reconciliation, where a wrong root would purge files. Every
    read-only consumer opened the same database without asking, so dropping
    one repository's ``graph.db`` into another repository (a copied file, a
    restored CI cache) served that repository's symbols and absolute paths
    under this repository's name, and exited 0 while doing it.

    Refusing to answer is not destructive the way purging is, so this check
    is deliberately narrower than the write-side one: it fires only on an
    unambiguously foreign graph. Four things are not that, and pass:

    * a graph with no authoritative File markers at all;
    * a graph of repo-relative paths, which carry no root identity;
    * a different spelling of the same root (macOS ``/var`` against
      ``/private/var``, a symlinked checkout) — resolved before comparing;
    * a graph whose files are not on this machine at all, which is stale or
      synthetic rather than another live checkout being served.
    """
    # Materialised, not consumed lazily: this runs on every command, so a
    # store that answers with something other than a list of paths must skip
    # the check rather than take the process down with it.
    markers = [str(path) for path in store.get_file_marker_paths()]
    absolute = [path for path in markers if Path(path).is_absolute()]
    if not absolute:
        return

    prefix = normalize_file_path(_canonical_repo_root(repo_root))
    prefix = prefix if prefix.endswith("/") else prefix + "/"
    if any(normalize_file_path(path).startswith(prefix) for path in absolute):
        return

    probe = absolute[:_ROOT_PROBE_LIMIT]
    if any(
        normalize_file_path(os.path.realpath(path)).startswith(prefix)
        for path in probe
    ):
        return

    elsewhere = next((path for path in probe if Path(path).exists()), None)
    if elsewhere is None:
        logger.debug(
            "Graph at %s holds no file under %s and none on this machine; "
            "treating it as stale rather than as another repository's graph.",
            store.db_path,
            repo_root,
        )
        return

    raise GraphRootMismatchError(
        f"the graph at {store.db_path} was built for a different repository "
        f"root: none of its {len(absolute)} file(s), such as "
        f"{normalize_file_path(elsewhere)}, are under {repo_root}. Run "
        "`code-review-graph build` here, or point --repo at the root it was "
        "built for."
    )


_MAX_DEPENDENT_HOPS = env_int("CRG_DEPENDENT_HOPS", 2)
_MAX_DEPENDENT_FILES = 500


def _keep_out_rules(ignore_patterns: list[str], parser: CodeParser) -> str:
    """Hash what decides, from its path alone, whether a file is left out."""
    # Sorted, as the nested output scan lists folders in no fixed order.
    rules = [sorted(set(ignore_patterns)), sorted(parser._extension_map.items()),
             parser._doc_links]
    return hashlib.sha256(json.dumps(rules).encode()).hexdigest()


def _removed_files_back(
    repo_root: Path,
    store: GraphStore,
    ignore_patterns: list[str],
    parser: CodeParser,
    vcs: str,
    still_listed: set[str] | None,
) -> list[str]:
    """Return the dropped files that a build would take again, and prune the rest.

    Under Git that is only a file Git tracks, or lists as untracked and not
    ignored, that install did not write. When Git cannot say, none is taken
    now; they stay on the list for a later update.

    A file its path alone keeps out moves to a second list, read again only
    when those rules change. Any other file stays only while it could come back
    unseen. *still_listed* holds the changes since the last synced commit: a
    file not in it is as that commit has it, so a diff will show its return.
    ``None`` under Git means that is not known, and all stay. Without Git no
    diff will ever tell, so a file still gone at this update is let go.
    """
    listed = _load_pending_paths(store, _REMOVED_FILES_KEY)
    rules = _keep_out_rules(ignore_patterns, parser)
    rules_changed = store.get_metadata(_KEPT_OUT_RULES_KEY) != rules
    removed = set(listed)
    if rules_changed:
        removed |= _load_pending_paths(store, _KEPT_OUT_FILES_KEY)
    if not removed:
        return []

    kept_out: set[str] = set()
    on_disk: set[str] = set()
    back: list[str] = []
    for rel_path in sorted(removed):
        full_path = repo_root / rel_path
        # The link check comes before anything that reads the file.
        if (
            not os.path.isfile(full_path)
            or os.path.islink(full_path)
            or _outside_or_below_symlink(repo_root, rel_path)
        ):
            continue
        on_disk.add(rel_path)
        # A file with no suffix is judged by its first line, which can change.
        if _should_ignore(rel_path, ignore_patterns) or (
            full_path.suffix and parser.detect_language(full_path) is None
        ):
            kept_out.add(rel_path)
        elif _keep_candidate(repo_root, rel_path, ignore_patterns, parser):
            back.append(rel_path)

    waiting = removed - kept_out
    if vcs != "git":
        waiting &= on_disk
    else:
        taken = files_git_would_take(repo_root, store, back) if back else []
        if still_listed is not None:
            waiting &= still_listed | set(back if taken is None else taken)
        back = taken or []

    # Written now, as an update that finds no change returns early. A file that
    # is back stays listed until the graph holds it.
    changes: dict[str, str] = {}
    if rules_changed or kept_out:
        if not rules_changed:
            kept_out |= _load_pending_paths(store, _KEPT_OUT_FILES_KEY)
        changes[_KEPT_OUT_FILES_KEY] = json.dumps(sorted(kept_out))
        changes[_KEPT_OUT_RULES_KEY] = rules
    if waiting != listed:
        changes[_REMOVED_FILES_KEY] = json.dumps(sorted(waiting))
    if changes:
        store.set_metadata_many(changes)
    return back


def _record_removed_files(
    repo_root: Path,
    store: GraphStore,
    recorded: set[str],
    to_remove: list[str],
    parsed: list[str],
) -> None:
    """Record the files this update drops, so a later one can add them back.

    Call it after parsing and before the removal. Only files the graph holds
    are added, so one that ``forget`` dropped is not brought back. A recorded
    file leaves the list once the graph holds it again, which only a file
    among *parsed* can newly do.

    So only the paths in question are looked up: a watch batch stays in step
    with its events, however long the list is.
    """
    returned = recorded & {Path(path).as_posix() for path in parsed}
    if not returned and not to_remove:
        return
    asked = {normalize_file_path(path) for path in to_remove} | {
        normalize_file_path(repo_root / rel_path) for rel_path in returned
    }
    held = store.get_files_with_edges(asked)
    held.update(path for path in asked - held if store.get_nodes_by_file(path))
    dropped = {normalize_file_path(path) for path in to_remove} & held
    keep = recorded - {
        rel_path for rel_path in returned
        if normalize_file_path(repo_root / rel_path) in held
    }
    for path in dropped:
        try:
            keep.add(Path(path).relative_to(repo_root).as_posix())
        except ValueError:
            continue
    if keep != recorded:
        store.set_metadata(_REMOVED_FILES_KEY, json.dumps(sorted(keep)))


def _single_hop_dependents(
    store: GraphStore, file_path: str, *, through_reexports: bool = True,
) -> set[str]:
    """Find files that directly depend on *file_path* (single hop).

    A file depends on *file_path* when it imports it, or when one of its
    edges calls, imports, inherits or implements a node defined in it. With
    *through_reexports* false, a file that only re-exports it is left out.
    """
    return store.get_direct_dependent_files(
        file_path, through_reexports=through_reexports,
    )


# These languages are parsed by bounded fallbacks or config readers, so no
# grammar package is loaded for them and probing one only costs a subprocess.
_NO_GRAMMAR_LANGUAGES = frozenset({"rescript", "vbnet", "yaml", "properties"})


def _prewarm_parser_probes(parser: Any, rel_paths: list[str]) -> None:
    """Pre-warm grammar load probes concurrently before spawning worker pool."""
    try:
        from . import parser as parser_mod
    except Exception:
        return
    probe_fn = getattr(parser_mod, "_parser_load_probe_succeeds", None)
    if getattr(probe_fn, "__qualname__", "") != "_parser_load_probe_succeeds":
        return
    ext_map = getattr(parser, "_extension_map", None)
    if not isinstance(ext_map, dict):
        return
    grammars: set[str] = set()
    for rel_path in rel_paths:
        suffix = Path(rel_path).suffix.lower()
        lang = ext_map.get(suffix)
        if not lang:
            continue
        if lang == "notebook":
            grammars.add("python")
        elif lang in ("vue", "svelte"):
            grammars.update(("javascript", "typescript", "html"))
        elif lang == "blade":
            grammars.update(("php", "html"))
        elif lang == "c" and suffix == ".h":
            grammars.update(("c", "cpp"))
        elif lang in _NO_GRAMMAR_LANGUAGES:
            continue
        else:
            grammars.add(lang)
    custom = getattr(parser, "_custom_languages", None) or {}
    grammars = {
        getattr(custom.get(g), "grammar", None) or g for g in grammars
    }
    unprobed = [
        g for g in grammars if g not in parser_mod._PARSER_PROBE_RESULTS
    ]
    if not unprobed:
        return
    if len(unprobed) == 1:
        probe_fn(unprobed[0])
        return
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=min(len(unprobed), _MAX_PARSE_WORKERS)
    ) as pool:
        list(pool.map(probe_fn, unprobed))


class DependentList(list):
    """A ``list[str]`` with a ``.truncated`` flag.

    When :func:`find_dependents` hits ``_MAX_DEPENDENT_FILES`` it truncates
    the result and sets ``truncated = True`` so callers can distinguish a
    complete expansion from a capped one.  See issue #261.

    This is a transparent ``list`` subclass — existing callers that iterate,
    ``len()``, or slice continue to work unchanged; only callers that
    specifically check ``.truncated`` benefit from the signal.
    """

    truncated: bool

    def __init__(self, items: list, *, truncated: bool = False) -> None:
        super().__init__(items)
        self.truncated = truncated


def find_dependents(
    store: GraphStore,
    file_path: str,
    max_hops: int = _MAX_DEPENDENT_HOPS,
) -> DependentList:
    """Find files that import from or depend on the given file.

    Performs up to *max_hops* iterations of expansion (default 2). A file
    that only re-exports one already found (``export * from "./x"``) is
    found too, but the files that import it are not: a body edit behind a
    popular barrel would otherwise re-parse every importer of the barrel.
    Their calls already point at the defining file, so they are first-step
    dependents of it anyway. A setting change does follow the barrel on
    (:func:`_importers_of_reached_files`).

    Stops once more than 500 files are found. Nearer hops are kept first, in
    path order, so a second-step file never pushes out a direct caller.

    Returns a :class:`DependentList` — a regular ``list[str]`` that also
    carries a ``.truncated`` flag.  When ``truncated is True`` the
    returned list is capped at ``_MAX_DEPENDENT_FILES`` and the full
    set of dependents was not explored.  See issue #261.
    """
    kept: list[str] = []
    visited: set[str] = {file_path}
    frontier: set[str] = {file_path}
    for hop in range(max_hops):
        onward_needed = hop + 1 < max_hops
        reached: set[str] = set()
        onward: set[str] = set()
        for fp in frontier:
            deps = _single_hop_dependents(store, fp) - visited
            reached |= deps
            if onward_needed and deps:
                onward |= deps & _single_hop_dependents(
                    store, fp, through_reexports=False,
                )
        visited |= reached
        fresh = sorted(reached)
        room = max(_MAX_DEPENDENT_FILES - len(kept), 0)
        kept.extend(fresh[:room])
        if len(fresh) > room:
            logger.warning(
                "Dependent expansion capped at %d files for %s",
                len(kept) + len(fresh) - room,
                file_path,
            )
            return DependentList(kept, truncated=True)
        frontier = onward
        if not frontier:
            break
    return DependentList(kept)


def _importers_of_reached_files(
    store: GraphStore, repo_root: Path, reached: set[str],
) -> set[str]:
    """Files that import the files a setting change reached, and theirs.

    A reached file is parsed again with the same bytes, so the loop over
    changed files never asks who imports it. Yet it can pass on what it
    imports (``export { x } from "@/x"``), and a file that calls through it
    must be resolved again too. Same hops and limit as
    :func:`find_dependents`, from all reached files at once. Returns
    repository-relative paths outside *reached*.
    """
    visited = {normalize_file_path(repo_root / rel_path) for rel_path in reached}
    frontier = set(visited)
    found: set[str] = set()
    for _hop in range(_MAX_DEPENDENT_HOPS):
        next_frontier: set[str] = set()
        for file_path in frontier:
            next_frontier |= _single_hop_dependents(store, file_path) - visited
        visited |= next_frontier
        found |= next_frontier
        frontier = next_frontier
        if not frontier:
            break
        if len(found) > _MAX_DEPENDENT_FILES:
            logger.warning(
                "Importers of the files a setting change reached capped at %d files",
                len(found),
            )
            break
    relative: set[str] = set()
    for file_path in found:
        try:
            relative.add(Path(file_path).relative_to(repo_root).as_posix())
        except ValueError:
            relative.add(file_path)
    return relative


class _ParsedFile(tuple):
    """``(rel_path, nodes, edges, error_or_none, file_hash)`` from a worker.

    A plain 5-tuple to every caller that unpacks it, which also carries
    ``seconds`` (the CPU time spent reading, hashing and parsing the file, by
    ``build_summary.parse_clock``) and ``size`` (its bytes) for the build
    summary. A tuple subclass rather than two more fields, so the shape
    callers and tests unpack stays the same; it pickles with its attributes,
    so a process pool returns them too.
    """

    seconds: float = 0.0
    size: int = 0


def _parsed_file(
    item: tuple[str, list, list, str | None, str], seconds: float, size: int,
) -> _ParsedFile:
    parsed = _ParsedFile(item)
    parsed.seconds = seconds
    parsed.size = size
    return parsed


def _parse_single_file(
    args: tuple[str, str],
) -> tuple[str, list, list, str | None, str]:
    """Parse one file in a process- or thread-pool worker.

    Returns ``(rel_path, nodes, edges, error_or_none, file_hash)``, as a
    :class:`_ParsedFile` that also says how long the file took and its size.
    Must be a module-level function so ``ProcessPoolExecutor`` can
    serialise it across processes.
    """
    rel_path, repo_root_str = args
    abs_path = Path(repo_root_str) / rel_path
    started = parse_clock()
    size = 0
    try:
        parser = getattr(_PARSE_WORKER_STATE, "parser", None)
        parser_repo_root = getattr(_PARSE_WORKER_STATE, "repo_root", None)
        if parser is None or parser_repo_root != repo_root_str:
            parser = _get_code_parser_cls()(Path(repo_root_str))
            _PARSE_WORKER_STATE.parser = parser
            _PARSE_WORKER_STATE.repo_root = repo_root_str
            # Making the worker's parser (a first import, in a new process)
            # is not this file's cost, so its time starts here.
            started = parse_clock()
        raw = abs_path.read_bytes()
        size = len(raw)
        fhash = hashlib.sha256(raw).hexdigest()
        nodes, edges = parser.parse_bytes(abs_path, raw)
        # The hash and what the parse found come back with this error: a full
        # build still stores them, as it always has, and an update keeps the
        # old rows if there are any.
        error = _GRAMMAR_NOT_LOADED if _grammar_failed(parser, abs_path, raw) else None
        return _parsed_file(
            (rel_path, nodes, edges, error, fhash), parse_clock() - started, size,
        )
    except Exception as e:
        return _parsed_file(
            (rel_path, [], [], str(e), ""), parse_clock() - started, size,
        )


# Most files one parse task carries. In a process pool every task costs a
# pickle round trip, so one task per file made builds about half again slower;
# 20 is the chunk size ``executor.map`` used before parsing was bounded.
_PARSE_CHUNK_SIZE = 20


def _parse_file_chunk(
    args_chunk: list[tuple[str, str]],
) -> list[tuple[str, list, list, str | None, str]]:
    """Parse a chunk of files in one pool task, in order.

    Module-level so ``ProcessPoolExecutor`` can pickle it.
    """
    return [_parse_single_file(args) for args in args_chunk]


def _bounded_parse_results(
    executor: Any,
    args_list: list[tuple[str, str]],
    max_outstanding: int,
    chunk_size: int = _PARSE_CHUNK_SIZE,
) -> Generator[tuple[str, list, list, str | None, str], None, None]:
    """Yield parsed files in input order, holding few results at once.

    ``executor.map`` sent every file to the pool at once, so on a large
    repository finished results piled up while the single SQLite writer
    stored them (#1232). Files now go to the pool in chunks of up to
    ``chunk_size``, with at most ``max_outstanding`` chunks queued or running,
    so at most ``max_outstanding + 1`` chunks of results are held. A small
    batch gets smaller chunks, so every slot still has work. Closing the
    generator cancels the chunks that have not started.
    """
    if max_outstanding < 1:
        raise ValueError("max_outstanding must be at least 1")
    if chunk_size < 1:
        raise ValueError("chunk_size must be at least 1")

    size = max(1, min(chunk_size, len(args_list) // max_outstanding))
    args_iter = iter(args_list)
    pending: deque[concurrent.futures.Future] = deque()

    def submit_next() -> bool:
        chunk = list(islice(args_iter, size))
        if not chunk:
            return False
        pending.append(executor.submit(_parse_file_chunk, chunk))
        return True

    try:
        for _ in range(max_outstanding):
            if not submit_next():
                break

        while pending:
            chunk_results = pending.popleft().result()
            # Refill first, so the workers parse while this chunk is stored.
            submit_next()
            yield from chunk_results
            del chunk_results
    finally:
        for future in pending:
            future.cancel()


def _canonical_repo_root(repo_root: Path) -> Path:
    """Return one stable identity for a repository root.

    Graph paths are anchored to the root supplied by the caller. Resolving the
    root once prevents equivalent spellings (notably ``.`` and an absolute
    path) from looking like two different repositories during reconciliation.
    """
    return Path(repo_root).expanduser().resolve()


def full_build(
    repo_root: Path,
    store: GraphStore,
    recurse_submodules: bool | None = None,
    enrich: bool | None = None,
    follow_symlinks: bool | None = None,
) -> dict:
    """Full rebuild of the entire graph.

    Args:
        repo_root: Repository root directory.
        store: Graph database store.
        recurse_submodules: If True, include files from git submodules.
            When *None*, falls back to ``CRG_RECURSE_SUBMODULES`` env var.
        enrich: If True, resolve Python method calls with Jedi (the
            ``enrichment`` extra). When *None*, falls back to
            ``CRG_ENABLE_ENRICHMENT``. Off by default.
        follow_symlinks: If True, also index files in symlinked folders,
            under paths inside the repository. When *None*, falls back to the
            ``CRG_FOLLOW_SYMLINKS`` env var. Default: off.
    """
    # Not ``started``: the serial parse loop below uses that name per file.
    build_started = time.perf_counter()
    repo_root = _canonical_repo_root(repo_root)
    parser = _get_code_parser_cls()(repo_root)
    no_parser: Counter[str] = Counter()
    files, followed, followed_dirs = _collect_files(
        repo_root, recurse_submodules, follow_symlinks, no_parser=no_parser,
    )
    # Read before parsing, saved once the files are stored. A setting saved
    # while the build runs then shows as changed on the next update. Read
    # later, the record could hold a shape the edges were not built from.
    import_settings = js_config_scope.read_settings(repo_root, files)
    stale_files = _reconcile_stale_files(repo_root, store, files)
    # Recorded before parsing: a record ahead of the graph is harmless, one
    # behind it would let a file outlive the link that brought it in.
    _store_followed(
        store,
        {normalize_file_path(repo_root / rel_path) for rel_path in followed},
        followed_dirs,
    )

    total_nodes = 0
    total_edges = 0
    errors = []
    cpp_errors: set[str] = set()
    file_count = len(files)
    profile = ParseProfile()

    use_serial = os.environ.get("CRG_SERIAL_PARSE", "") == "1"

    if use_serial or file_count < _SERIAL_PARSE_BELOW:
        # Serial fallback (for debugging or tiny repos)
        for i, rel_path in enumerate(files, 1):
            full_path = repo_root / rel_path
            parsed: tuple[list, list, str] | None = None
            started = parse_clock()
            parse_seconds: float | None = None
            size = 0
            try:
                source = full_path.read_bytes()
                size = len(source)
                fhash = hashlib.sha256(source).hexdigest()
                nodes, edges = parser.parse_bytes(full_path, source)
                # Stop the clock here, as a pool worker does: relinking runs
                # after the worker returns, so it is not the file's parse time.
                parse_seconds = parse_clock() - started
                _relink_edges(edges, repo_root, followed_dirs)
                parsed = (nodes, edges, fhash)
            except (OSError, PermissionError) as e:
                errors.append({"file": rel_path, "error": str(e)})
                if parser.detect_language(full_path) == "cpp":
                    cpp_errors.add(str(rel_path))
            except Exception as e:
                logger.warning("Error parsing %s: %s", rel_path, e)
                errors.append({"file": rel_path, "error": str(e)})
                if parser.detect_language(full_path) == "cpp":
                    cpp_errors.add(str(rel_path))
            if parse_seconds is None:
                parse_seconds = parse_clock() - started
            profile.record(rel_path, parse_seconds, size)
            if parsed is not None:
                # Deliberately outside the handlers above. A file this loop
                # could not *parse* is reported and keeps no rows; a file it
                # could not *write* is a different thing entirely — the usual
                # cause is another process holding the SQLite write lock — and
                # filing that as a parse error let the build carry on, write
                # the VCS anchor and exit 0 while those files were missing
                # from the graph for good. The build stops instead, so no
                # anchor is written and the next run rebuilds.
                store.store_file_nodes_edges(str(full_path), *parsed)
                total_nodes += len(parsed[0])
                total_edges += len(parsed[1])
            if i % 50 == 0 or i == file_count:
                logger.info("Progress: %d/%d files parsed", i, file_count)
    else:
        # Parallel parsing — store calls remain serial (SQLite single-writer).
        # Executor kind auto-selected: process for normal CLI/automation;
        # thread for MCP stdio to avoid pipe-handle inheritance deadlocks and
        # orphan workers (issues #46, #136, PR #615). Override via
        # CRG_PARSE_EXECUTOR env.
        _prewarm_parser_probes(parser, files)
        args_list = [(rel_path, str(repo_root)) for rel_path in files]
        with _parse_executor(_MAX_PARSE_WORKERS) as executor:
            with closing(_bounded_parse_results(
                executor,
                args_list,
                max_outstanding=2 * _MAX_PARSE_WORKERS,
            )) as results:
                for i, item in enumerate(results, 1):
                    rel_path, nodes, edges, error, fhash = item
                    profile.record_result(item)
                    if error == _GRAMMAR_NOT_LOADED:
                        # The probe has warned once for the language; one
                        # error per file would flood a large repository.
                        error = None
                    if error:
                        logger.warning("Error parsing %s: %s", rel_path, error)
                        errors.append({"file": rel_path, "error": error})
                        if parser.detect_language(repo_root / rel_path) == "cpp":
                            cpp_errors.add(str(rel_path))
                        continue
                    full_path = repo_root / rel_path
                    _relink_edges(edges, repo_root, followed_dirs)
                    store.store_file_nodes_edges(
                        str(full_path),
                        nodes,
                        edges,
                        fhash,
                    )
                    total_nodes += len(nodes)
                    total_edges += len(edges)
                    if i % 200 == 0 or i == file_count:
                        logger.info("Progress: %d/%d files parsed", i, file_count)

    built_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    store.set_metadata("last_updated", built_at)
    store.set_metadata("last_build_type", "full")
    store.set_metadata("intentionally_incomplete", "0")
    store.set_metadata(
        VERIFIED_FILE_COUNT_KEY, "0" if errors else str(len(store.get_all_files()))
    )
    _store_cpp_identity_pending(store, cpp_errors)
    # A failed file holds no rows, so nothing of the old nested scope remains.
    store.set_metadata(_NESTED_SCOPE_METADATA_KEY, NESTED_SCOPE_IDENTITY_VERSION)
    store.set_metadata(_NESTED_SCOPE_PENDING_KEY, "[]")
    store.set_metadata(_REMOVED_FILES_KEY, "[]")
    store.set_metadata(_KEPT_OUT_FILES_KEY, "[]")
    store.set_metadata(_JAVA_RECORD_METADATA_KEY, JAVA_RECORD_IDENTITY_VERSION)
    # Record the attempted C# format and retry only failed files. Holding the
    # entire version gate open for one bad file repeats a full build (#944).
    store.set_metadata(_CSHARP_IDENTITY_METADATA_KEY, CSHARP_IDENTITY_VERSION)
    store.set_metadata(_CSHARP_PENDING_METADATA_KEY, json.dumps(sorted(
        error["file"] for error in errors if _has_extension(error["file"], ".cs")
    )))
    # Post-processing cannot redo these, so they run while the marker still
    # says in progress: a process killed here gets a full rebuild.
    python_stats = _run_python_resolver(store)
    rescript_stats = _run_rescript_resolver(store)
    spring_stats = _run_spring_resolver(store)
    aop_stats = _run_aop_resolver(store)
    spring_event_stats = _run_spring_event_resolver(store)
    temporal_stats = _run_temporal_resolver(store)
    hcl_stats = _run_hcl_resolver(store)
    _run_helm_resolver(store)
    scoped_stats = _run_scoped_resolver(store, repo_root)
    jedi_stats = _run_jedi_enrichment(store, repo_root, enrich=enrich)
    _relink_stored_edges(store, repo_root, followed_dirs)
    doc_link_stats = _run_doc_links(store)
    _refresh_target_resolution(store)
    store.set_metadata(_DEPENDENTS_PENDING_KEY, "[]")
    # Every file was parsed by this copy, so the graph's rows are its parser's,
    # except a failed file's that are left from before: those go on the
    # failed list. A failed file with no rows has nothing out of date.
    parser_epoch.record_full_parse(
        store,
        seconds=time.perf_counter() - build_started,
        failed=[
            error["file"] for error in errors
            if store.get_nodes_by_file(str(repo_root / error["file"]))
        ],
        built_at=built_at,
    )
    js_config_scope.save_record(store, import_settings)
    # Storing is over: every file that could be parsed has its rows. Recorded
    # before the anchor and before post-processing, so a process killed from
    # here on leaves a graph that ``postprocess`` can genuinely finish, told
    # apart from one killed mid-parse that only a build can repair.
    advance_to_postprocess_pending(store)
    # Failed files are reported in ``errors`` and simply hold no rows; the
    # anchor still describes the commit the stored files were parsed at.
    _store_vcs_metadata(repo_root, store)
    store.commit()

    build_summary = summarize(
        scope="repo",
        with_parser=sum(1 for path in files if not _is_doc_path(path)),
        no_parser=no_parser,
        profile=profile,
        small=small_graph_size(store),
    )
    return {
        "files_parsed": len(files),
        "stale_files_removed": len(stale_files),
        "total_nodes": total_nodes,
        "total_edges": total_edges,
        "errors": errors,
        "python_resolution": python_stats,
        "rescript_resolution": rescript_stats,
        "spring_resolution": spring_stats,
        "aop_resolution": aop_stats,
        "event_resolution": spring_event_stats,
        "temporal_resolution": temporal_stats,
        "hcl_resolution": hcl_stats,
        "scoped_resolution": scoped_stats,
        "jedi_enrichment": jedi_stats,
        "doc_links": doc_link_stats,
        **({"build_summary": build_summary} if build_summary else {}),
    }


def _relative_update_input(repo_root: Path, path: str) -> str:
    """Return *path* relative to *repo_root* when it is absolute and inside it.

    Update inputs are repo-relative, and the ignore rules are anchored to the
    repository root, so an absolute path handed in by a caller would be matched
    against patterns such as ``/tmp/**`` by its filesystem spelling instead of
    its place in the repository. Paths outside the root are returned unchanged
    and are left to stale-file reconciliation.
    """
    candidate = Path(path)
    if not candidate.is_absolute():
        return path
    try:
        return candidate.relative_to(repo_root).as_posix()
    except ValueError:
        return path


def _same_interface(
    parser: CodeParser,
    path: Path,
    rel_path: str,
    stored: list[GraphNode],
    parsed_early: dict[str, tuple[list, list, str, float, int]],
) -> bool:
    """Whether an edited file still looks the same to the files that import it.

    The parse that answers this is left in *parsed_early*, with its hash, its
    duration and the size of the file, so the file is not parsed twice.
    """
    before = next(
        (node.extra.get(INTERFACE_KEY) for node in stored if node.kind == "File"), None,
    )
    if before is None or path.is_symlink() or not path.is_file():
        return False
    if not _parse_early(parser, path, rel_path, parsed_early):
        return False
    nodes = parsed_early[rel_path][0]
    return bool(nodes) and nodes[0].extra.get(INTERFACE_KEY) == before


def _parse_early(
    parser: CodeParser,
    path: Path,
    rel_path: str,
    parsed_early: dict[str, tuple[list, list, str, float, int]],
) -> bool:
    """Parse a file ahead of the others into *parsed_early*. False if it failed."""
    started = parse_clock()
    try:
        source = path.read_bytes()
        nodes, edges = parser.parse_bytes(path, source)
    except Exception as exc:
        # The update parses the file again and reports the error.
        logger.debug("Could not parse %s early: %s", rel_path, exc)
        return False
    if _grammar_failed(parser, path, source):
        # Left to the update's own parse, which reports the file as failed so
        # that it keeps its rows.
        return False
    parsed_early[rel_path] = (
        nodes, edges, hashlib.sha256(source).hexdigest(),
        parse_clock() - started, len(source),
    )
    return True


def incremental_update(
    repo_root: Path,
    store: GraphStore,
    base: str = "HEAD~1",
    changed_files: list[str] | None = None,
    reconcile_stale: bool = True,
    enrich: bool | None = None,
    follow_symlinks: bool | None = None,
    *,
    reconcile_followed: bool = False,
    keep_anchor: bool = False,
    recurse_submodules: bool | None = None,
    parser_reparse: bool = False,
) -> dict:
    """Incremental update: re-parse changed + dependent files only.

    *enrich* and *recurse_submodules* are as for :func:`full_build`; the
    second is used only when this update has to parse every file.

    *parser_reparse* lets this update parse every file when the parser changed
    since the last full build. Only ``build_or_update_graph`` turns it on: it
    marks the build as running first and rebuilds flows and communities whole
    after, even when a file fails. A full parse gives every node a new id, so
    a caller that does not, such as the watcher, would leave flows and
    communities pointing at nodes that are gone. Such callers leave the
    re-parse to the next plain update.

    *follow_symlinks* matches :func:`full_build`: when on (or when the graph
    holds files a followed folder brought in), a reconciling update also
    adds files that symlinked folders now reach and drops the ones they no
    longer reach, so it agrees with a full build. ``None`` falls back to
    ``CRG_FOLLOW_SYMLINKS``. *reconcile_followed* does only that part, and
    re-reads only the followed files: the watcher uses it when a link
    changes, a file changes in a followed folder outside the repository, or
    a file is added or removed in a followed folder inside it.

    A path that leaves the repository or goes through a symlink is parsed
    only when it is a file the followed folders reach; any other such path
    is treated as gone.

    *keep_anchor* leaves the stored commit (``git_head_sha``) as it is. A pass
    over files a skipped run named uses it: it reads only those files, so if
    HEAD moved meanwhile, moving the anchor would hide that commit's files from
    every later update.
    """
    repo_root = _canonical_repo_root(repo_root)
    follow = follow_symlinks_enabled(follow_symlinks)
    if reconcile_stale:
        _assert_graph_matches_root(repo_root, store)
    parser = _get_code_parser_cls()(repo_root)
    ignore_patterns = _load_ignore_patterns(repo_root)
    vcs = detect_vcs(repo_root)
    stored_git_sha = store.get_metadata("git_head_sha") if vcs == "git" else None
    authoritative_git_sync = (
        changed_files is None
        and bool(stored_git_sha)
        and base == stored_git_sha
    )

    # ``build_or_update_graph`` makes this choice before it gets here; this
    # covers the case where the parser moved between its check and this one.
    parser_check = parser_epoch.check_store(store)
    if parser_check.record_replaced:
        # An older copy wrote rows since the record. This update writes the
        # key the check compares, which would make the record look whole
        # again, so blank it: the graph stays unknown until a build.
        parser_epoch.clear_record(store)
    if parser_reparse and parser_check.reparse_on_update:
        logger.info("%s Re-parsing every file now.", parser_check.problem)
        rebuilt = full_build(
            repo_root, store, recurse_submodules, enrich=enrich, follow_symlinks=follow,
        )
        return {
            "files_updated": rebuilt["files_parsed"],
            "files_parsed": rebuilt["files_parsed"],
            "total_nodes": rebuilt["total_nodes"],
            "total_edges": rebuilt["total_edges"],
            "changed_files": list(changed_files or []),
            "dependent_files": [],
            "stale_files_removed": rebuilt["stale_files_removed"],
            "errors": rebuilt["errors"],
            "identity_rebuild": True,
            "parser_reparse": True,
            "python_resolution": rebuilt["python_resolution"],
            "rescript_resolution": rebuilt["rescript_resolution"],
            "spring_resolution": rebuilt["spring_resolution"],
            "event_resolution": rebuilt["event_resolution"],
            "temporal_resolution": rebuilt["temporal_resolution"],
            "hcl_resolution": rebuilt["hcl_resolution"],
        }
    if parser_check.state != parser_epoch.CURRENT:
        logger.debug("Parser record is %s: %s", parser_check.state, parser_check.message)
    # Files whose rows another copy's parser wrote: parsed again, whatever
    # their hash. Files this parser failed on are not: the same bytes fail
    # again, so they wait for a change like any other file.
    current_parser = parser_check.state == parser_epoch.CURRENT
    listed_pending = set(parser_check.pending_files) if current_parser else set()
    # ``forget`` takes its files off the list. A release that knows nothing of
    # the list leaves them on it, but marks the graph (every release since
    # 2.4.0 does), so then only a file the graph still holds is parsed again.
    # Otherwise every listed file is, even one the other parser left with no
    # rows. A file that is gone or now ignored is skipped further down.
    pending_parser = listed_pending
    if parser_check.has_forgotten_files:
        pending_parser = {
            path for path in listed_pending if store.get_nodes_by_file(str(repo_root / path))
        }
    failed_parser = set(parser_check.failed_files) if current_parser else set()

    identity_pending = _load_cpp_identity_pending(store)
    if (
        identity_pending is None
        and store.get_metadata(_CPP_IDENTITY_METADATA_KEY) != CPP_IDENTITY_VERSION
        and store.has_nodes_for_language("cpp")
    ):
        logger.info(
            "C++ identity format changed; rebuilding the graph before incremental update",
        )
        rebuilt = full_build(
            repo_root, store, recurse_submodules, enrich=enrich, follow_symlinks=follow,
        )
        return {
            "files_updated": rebuilt["files_parsed"],
            "total_nodes": rebuilt["total_nodes"],
            "total_edges": rebuilt["total_edges"],
            "changed_files": list(changed_files or []),
            "dependent_files": [],
            "errors": rebuilt["errors"],
            "identity_rebuild": True,
            "python_resolution": rebuilt["python_resolution"],
            "rescript_resolution": rebuilt["rescript_resolution"],
            "spring_resolution": rebuilt["spring_resolution"],
            "event_resolution": rebuilt["event_resolution"],
            "temporal_resolution": rebuilt["temporal_resolution"],
            "hcl_resolution": rebuilt["hcl_resolution"],
            **(
                {"build_summary": rebuilt["build_summary"]}
                if rebuilt.get("build_summary") else {}
            ),
        }

    # Determine changed files
    if changed_files is None:
        changed_files = get_changed_files(
            repo_root,
            base,
            strict=authoritative_git_sync,
        )
    csharp_upgrade = (
        store.get_metadata(_CSHARP_IDENTITY_METADATA_KEY) != CSHARP_IDENTITY_VERSION
        and store.has_nodes_for_language("csharp")
    )
    pending_csharp = set(json.loads(store.get_metadata(_CSHARP_PENDING_METADATA_KEY) or "[]"))
    if csharp_upgrade:
        pending_csharp.update(
            Path(row[0]).relative_to(repo_root).as_posix()
            for row in store._conn.execute(
                "SELECT DISTINCT file_path FROM nodes WHERE language = 'csharp'",
            )
            if Path(row[0]).is_relative_to(repo_root)
        )
    nested_upgrade = (
        store.get_metadata(_NESTED_SCOPE_METADATA_KEY) != NESTED_SCOPE_IDENTITY_VERSION
    )
    pending_nested = _load_pending_paths(store, _NESTED_SCOPE_PENDING_KEY)
    if nested_upgrade:
        pending_nested |= _nested_scope_files(store, repo_root)
        if not pending_nested:
            # Nothing holds the old spelling, so there is nothing to migrate.
            store.set_metadata(_NESTED_SCOPE_METADATA_KEY, NESTED_SCOPE_IDENTITY_VERSION)
            nested_upgrade = False
    java_record_upgrade = (
        store.get_metadata(_JAVA_RECORD_METADATA_KEY) != JAVA_RECORD_IDENTITY_VERSION
    )
    if java_record_upgrade:
        java_record_files = _java_record_files(store, repo_root)
        pending_nested |= java_record_files
        if not java_record_files:
            store.set_metadata(_JAVA_RECORD_METADATA_KEY, JAVA_RECORD_IDENTITY_VERSION)
            java_record_upgrade = False
    content_mismatches: list[str] = []
    current_hashes: dict[str, str] = {}
    known_text: set[str] | None = None
    followed_new: list[str] = []
    followed_gone: list[str] = []
    followed_record: set[str] | None = None
    followed_dirs: dict[str, str] | None = None
    if reconcile_stale or reconcile_followed:
        followed_new, followed_gone, followed_record, followed_dirs = _followed_files_delta(
            repo_root, store, follow, ignore_patterns, parser,
        )
        if followed_record is not None:
            # Written before parsing, as in full_build.
            _store_followed(store, followed_record, followed_dirs)
    if reconcile_followed and not reconcile_stale:
        content_mismatches, current_hashes, _text = _find_content_mismatches(
            repo_root,
            store,
            only=(followed_record or set()) | _load_followed_files(store),
        )
    if reconcile_stale:
        # The content scan reads every indexed file once; the hashes and the
        # binary check it produces are reused below so nothing is read twice.
        # Watch batches disable stale reconciliation to remain proportional to
        # filesystem events; reverted content arrives in those events and is
        # covered by the normal hash check.
        content_mismatches, current_hashes, known_text = _find_content_mismatches(
            repo_root,
            store,
        )
    removed_back = (
        _removed_files_back(
            repo_root, store, ignore_patterns, parser, vcs,
            still_listed=set(changed_files) if authoritative_git_sync else None,
        )
        if reconcile_stale else []
    )
    removed_before = _load_pending_paths(store, _REMOVED_FILES_KEY)
    # Files on disk that are not part of the project: those in the graph leave
    # it, and those a diff goes on listing (until the removal is committed) are
    # not put back. A file Git has under another name goes in under that one.
    left_out: dict[str, str | None] = {}
    left_out_stored: list[str] = []
    in_graph: dict[str, str] = {}
    if reconcile_stale:
        prefix = normalize_file_path(repo_root).rstrip("/") + "/"
        # Files behind a followed link stay anyway, as Git lists the link.
        # Taken out here, they do not cost a second question to Git.
        in_graph = {
            path.removeprefix(prefix): path
            for path in (known_text or set()) - _load_followed_files(store)
            if path.startswith(prefix)
        }
        left_out = _files_git_leaves_out(
            repo_root,
            [*in_graph, *(path for path in changed_files if os.path.isfile(repo_root / path))],
            recurse_submodules,
        )
        left_out_stored = sorted(in_graph[path] for path in left_out.keys() & in_graph.keys())
    git_names = {name for name in left_out.values() if name}
    if followed_dirs is None:
        followed_dirs = _load_followed_dirs(store) if follow else {}
    if not follow:
        followed_dirs = {}
    # Paths through a symlink, or out of the repository, that may be parsed.
    followed_allowed = (
        followed_record if followed_record is not None
        else (_load_followed_files(store) if follow else set())
    )
    changed_files = list(
        dict.fromkeys(
            [
                _relative_update_input(repo_root, p)
                for p in [
                    *changed_files, *content_mismatches,
                    *sorted(pending_csharp), *sorted(pending_nested), *followed_new,
                    *sorted(pending_parser), *removed_back,
                    *left_out_stored, *sorted(git_names),
                ]
            ]
        )
    )
    if followed_gone:
        gone = set(followed_gone)
        changed_files = [
            p for p in changed_files if normalize_file_path(repo_root / p) not in gone
        ]
    # Defer permanent stale removal until after flow/community capture (#569).
    stale_files = (
        _reconcile_stale_files(
            repo_root, store, known_text=known_text, remove=False,
        )
        if reconcile_stale
        else []
    )
    if followed_gone or left_out_stored:
        stale_files = sorted({*stale_files, *followed_gone, *left_out_stored})

    # A changed tsconfig, jsconfig, package.json or pnpm-workspace.yaml can
    # send an unchanged file's imports elsewhere, so the files under its reach
    # are re-parsed too (their bytes are the same, so only edges are replaced).
    # Worked out before the check below: a setting can change back with no
    # path listed at all.
    config_scope = js_config_scope.affected_files(
        store, repo_root, [*changed_files, *stale_files],
    )

    # A failed importer, or a file a stopped update had to read, still needs a
    # retry even if the diff is now empty.
    dependents_pending = _load_dependents_pending(store, repo_root)
    # Authoritative empty syncs (``base`` equals the last-stored HEAD) must
    # still fall through to the freshness write below — otherwise an empty
    # commit leaves the graph looking stale (#952 / PR #673 review).
    if (
        not changed_files
        and not stale_files
        and not identity_pending
        and not dependents_pending
        and not authoritative_git_sync
        and not config_scope.files
    ):
        if config_scope.record is not None:
            js_config_scope.save_record(store, config_scope.record)
        return {
            "files_updated": 0,
            "total_nodes": 0,
            "total_edges": 0,
            "changed_files": [],
            "dependent_files": [],
            "stale_files_removed": 0,
            "flow_entry_point_qns": [],
            "communities_were_affected": False,
            "errors": [],
            "freshness_advanced": False,
        }

    # Find dependent files (files that import from changed files)
    dependent_files: set[str] = set(dependents_pending)
    # Parsed here to see whether their importers are affected, and reused below.
    # A larger batch is left to the parse workers.
    few_changes = len(changed_files) < _SERIAL_PARSE_BELOW
    # Jedi follows what a function returns into its body, so with it on, the
    # importers of an edited Python file are always parsed again.
    jedi_on = _enrichment_skip_reason(enrich) is None
    parsed_early: dict[str, tuple[list, list, str, float, int]] = {}
    for rel_path in changed_files:
        full_path = normalize_file_path(repo_root / rel_path)
        # Duplicate watch notifications do not invalidate dependents. A real
        # content change does: an unchanged importer's resolved edges can still
        # refer to the old export identity, so its own hash is not sufficient.
        # A path with no rows has no stored hash to compare, and may be a large
        # file the graph never indexes, so it is not read here.
        existing = store.get_nodes_by_file(full_path)
        if rel_path in left_out and not existing:
            continue
        same_interface = False
        # A nested-scope upgrade renames this file's members, so whoever
        # resolved a call to the old names must be re-resolved too. So may a
        # pending file's: this parser can name its members differently.
        if existing and rel_path not in pending_nested and rel_path not in pending_parser:
            try:
                current_hash = current_hashes.get(normalize_file_path(rel_path))
                if current_hash is None:
                    current_hash = hashlib.sha256((repo_root / rel_path).read_bytes()).hexdigest()
                    current_hashes[normalize_file_path(rel_path)] = current_hash
                if existing[0].file_hash == current_hash and rel_path not in left_out:
                    continue
            except (OSError, PermissionError):
                pass
            same_interface = (
                few_changes
                and not (jedi_on and rel_path.endswith(".py"))
                and full_path not in stale_files
                and not _should_ignore(rel_path, ignore_patterns)
                and _same_interface(
                    parser, repo_root / rel_path, rel_path, existing, parsed_early,
                )
            )
        deps = find_dependents(store, full_path)
        # An edit inside a function changes nothing its importers read, so the
        # edges they have stay right. Not a call Jedi resolved, though: Jedi
        # reads function bodies, and that edge may now be wrong even when Jedi
        # is off in this update. Parsing the importer again drops it.
        if same_interface and not store.has_jedi_calls_in(deps):
            continue
        for d in deps:
            # Relative and with forward slashes on Windows too, like the changed
            # files, so one file is not listed twice.
            try:
                dependent_files.add(Path(d).relative_to(repo_root).as_posix())
            except ValueError:
                dependent_files.add(d)

    if config_scope.files:
        dependent_files |= config_scope.files
        dependent_files |= _importers_of_reached_files(store, repo_root, config_scope.files)

    # Combine changed + dependent
    all_files = set(changed_files) | dependent_files | (identity_pending or set())
    remaining_identity = set(identity_pending or [])

    total_nodes = 0
    total_edges = 0
    errors = []
    missing_paths: set[str] = set()

    # Separate deleted/unparseable files from files that need re-parsing
    to_parse: list[str] = []
    # Importers re-parsed with unchanged bytes, and the hash that was checked.
    edges_only: dict[str, str] = {}
    # For the build summary: of the files this update was asked about, how
    # many have a parser, and which source-like ones have none.
    asked_about = set(changed_files)
    changed_with_parser = 0
    changed_no_parser: Counter[str] = Counter()
    for rel_path in all_files:
        if _should_ignore(rel_path, ignore_patterns):
            if rel_path in remaining_identity:
                ignored_path = repo_root / rel_path
                if (
                    normalize_file_path(ignored_path) in stale_files
                    or not store.get_nodes_by_file(str(ignored_path))
                ):
                    # Nothing of this file is in the graph (it was removed as
                    # stale, or never parsed), so there is nothing to migrate.
                    remaining_identity.discard(rel_path)
                else:
                    errors.append({
                        "file": rel_path,
                        "error": "Identity migration pending for ignored file",
                    })
            continue
        if rel_path in left_out:
            # The rows it may have go with the stale files.
            remaining_identity.discard(rel_path)
            continue
        abs_path = repo_root / rel_path
        if (
            abs_path.is_symlink()
            or not abs_path.is_file()
            or (
                _outside_or_below_symlink(repo_root, rel_path)
                and normalize_file_path(abs_path) not in followed_allowed
            )
        ):
            remaining_identity.discard(rel_path)
            if normalize_file_path(abs_path) not in stale_files:
                missing_paths.add(normalize_file_path(abs_path))
            continue
        if parser.detect_language(abs_path) is None:
            if rel_path in asked_about:
                count_no_parser(changed_no_parser, abs_path.suffix)
            continue
        if rel_path in asked_about and not _is_doc_path(rel_path):
            changed_with_parser += 1
        # Quick hash check to skip unchanged files
        normalized_path = normalize_file_path(rel_path)
        fhash = current_hashes.get(normalized_path)
        if fhash is None:
            try:
                raw = abs_path.read_bytes()
                fhash = hashlib.sha256(raw).hexdigest()
            except (OSError, PermissionError):
                fhash = None
        try:
            existing_nodes = store.get_nodes_by_file(str(abs_path))
            if (
                rel_path not in pending_csharp
                and rel_path not in pending_nested
                and rel_path not in pending_parser
                and rel_path not in remaining_identity
                and fhash is not None
                and existing_nodes
                and existing_nodes[0].file_hash == fhash
            ):
                if rel_path not in dependent_files:
                    continue
                edges_only[rel_path] = fhash
        except (OSError, PermissionError):
            pass
        to_parse.append(rel_path)

    # Capture flow/community memberships BEFORE node replacement or permanent
    # deletion. After nodes are removed/recreated the old IDs are gone, so
    # postprocess can no longer discover affected flows via membership JOINs
    # (#569). Include deleted/renamed/stale paths here — not only to_parse.
    # A failed parse keeps its flow/community state. A successful one remaps it
    # below; nothing is deleted unless its file is gone, because the hooks run
    # ``update --skip-flows`` and would never get the flows back.
    from .communities import (
        capture_community_assignments,
        purge_empty_communities,
        remap_community_assignments,
    )
    from .flows import (
        capture_affected_flow_entry_points,
        capture_flow_node_ids,
        clear_flows_for_files,
        expand_changed_file_paths,
        purge_orphan_flow_data,
        remap_flow_node_ids,
    )

    # Pass raw relative/absolute paths; expand_changed_file_paths owns
    # variant generation so we do not expand twice per update.
    lifecycle_inputs = [
        *[rel_path.replace("\\", "/") for rel_path in to_parse],
        *missing_paths,
        *stale_files,
    ]
    lifecycle_paths = expand_changed_file_paths(
        store, lifecycle_inputs, repo_root=repo_root,
    )
    community_by_qn = capture_community_assignments(store, lifecycle_paths)
    # The symbols a doc may name in the files about to change, read again once
    # they are stored, so the doc link pass checks only what changed.
    doc_scope_paths = sorted({
        *(normalize_file_path(str(repo_root / rel_path)) for rel_path in to_parse),
        *missing_paths,
        *stale_files,
    })
    doc_symbols_before = _doc_link_symbols(store, doc_scope_paths)
    cleared_entry_qns: set[str] = set()
    flow_node_ids: dict[int, str] = {}

    # Stored paths of the files re-parsed here. Re-parsing replaces a file's
    # edges, so these are the only files the Jedi step needs to scan again.
    reparsed_paths: list[str] = []

    def store_parsed(rel_path: str, nodes: list, edges: list, fhash: str) -> None:
        reparsed_paths.append(str(repo_root / rel_path))
        _relink_edges(edges, repo_root, followed_dirs)
        # Same bytes, same symbols: keep the node ids that flows and communities
        # refer to. Only what the file's edges resolve to can have moved.
        if edges_only.get(rel_path) == fhash:
            store.store_file_edges(str(repo_root / rel_path), edges)
            return
        file_paths = expand_changed_file_paths(store, [rel_path], repo_root=repo_root)
        cleared_entry_qns.update(capture_affected_flow_entry_points(store, file_paths))
        flow_node_ids.update(capture_flow_node_ids(store, file_paths))
        store.store_file_nodes_edges(str(repo_root / rel_path), nodes, edges, fhash)

    def keeps_old_rows(rel_path: str, nodes: list) -> bool:
        """Whether a parse that lost a grammar leaves the file as it is.

        A part result would replace the full rows. A file with no rows is
        stored with what the parse found, as a full build does.
        """
        return (
            not nodes
            or rel_path in not_renamed
            or bool(store.get_nodes_by_file(str(repo_root / rel_path)))
        )

    def remove_stored(paths: list[str]) -> int:
        remove_paths = expand_changed_file_paths(store, paths, repo_root=repo_root)
        cleared_entry_qns.update(clear_flows_for_files(store, remove_paths))
        # Return incoming C# calls to their raw references while the deleted
        # declarations can still be joined, so a recreated type binds again.
        restore_csharp_references(store, paths)
        return store.remove_files_permanently(paths, stored_paths=True)

    # Before the first write, and taken back after the last one. If this update
    # stops in between, the next one reads these files again: a changed file
    # that is stored or gone no longer leads it to the importers.
    to_read = set(to_parse)
    if to_read != dependents_pending:
        store.set_metadata(_DEPENDENTS_PENDING_KEY, json.dumps(sorted(to_read)))

    # A file goes in under Git's name before the disk's name goes out, so a stop
    # in between loses neither. One that does not parse keeps the rows it has.
    not_renamed: set[str] = set()
    for rel_path in sorted(git_names & to_read):
        full_path = str(repo_root / rel_path)
        if store.get_nodes_by_file(full_path):
            continue
        if not _parse_early(parser, repo_root / rel_path, rel_path, parsed_early):
            not_renamed.add(rel_path)
            continue
        # Stored once more below: taking the old name out takes along the edges
        # that name it.
        nodes, edges, fhash, _seconds, _size = parsed_early[rel_path]
        store.store_file_nodes_edges(full_path, nodes, edges, fhash)
    if not_renamed:
        kept = {
            in_graph[path] for path, name in left_out.items()
            if name in not_renamed and path in in_graph
        }
        left_out_stored = [path for path in left_out_stored if path not in kept]
        stale_files = [path for path in stale_files if path not in kept]

    # Before any parse: these files are still on disk, so an importer parsed
    # again names them, and a later removal would take that new edge along.
    removed_files = 0
    if left_out_stored:
        # Recorded first, while the graph holds them. Git can take such a file
        # back with no diff to show it, as when ``git rm --cached`` is undone.
        # One that stays under Git's name is not gone.
        _record_removed_files(
            repo_root, store, removed_before,
            [path for path in left_out_stored if left_out[path.removeprefix(prefix)] is None], [],
        )
        removed_before = _load_pending_paths(store, _REMOVED_FILES_KEY)
        removed_files = remove_stored(left_out_stored)

    use_serial = os.environ.get("CRG_SERIAL_PARSE", "") == "1"
    parsed_files = 0
    profile = ParseProfile()

    for rel_path in [path for path in to_parse if path in parsed_early]:
        nodes, edges, fhash, seconds, size = parsed_early[rel_path]
        profile.record(rel_path, seconds, size)
        store_parsed(rel_path, nodes, edges, fhash)
        remaining_identity.discard(rel_path)
        parsed_files += 1
        total_nodes += len(nodes)
        total_edges += len(edges)
    # ``to_parse`` stays whole: the parser record below needs every file stored.
    still_to_parse = [path for path in to_parse if path not in parsed_early]

    if use_serial or len(still_to_parse) < _SERIAL_PARSE_BELOW:
        for rel_path in still_to_parse:
            abs_path = repo_root / rel_path
            started = parse_clock()
            size = 0
            try:
                source = abs_path.read_bytes()
                size = len(source)
                fhash = hashlib.sha256(source).hexdigest()
                nodes, edges = parser.parse_bytes(abs_path, source)
                if _grammar_failed(parser, abs_path, source) and keeps_old_rows(
                    rel_path, nodes,
                ):
                    raise RuntimeError(_GRAMMAR_NOT_LOADED)
            except (OSError, PermissionError) as e:
                errors.append({"file": rel_path, "error": str(e)})
                continue
            except Exception as e:
                logger.warning("Error parsing %s: %s", rel_path, e)
                errors.append({"file": rel_path, "error": str(e)})
                profile.record(rel_path, parse_clock() - started, size)
                continue
            profile.record(rel_path, parse_clock() - started, size)
            # Parse succeeded: note this file's flows, then replace its nodes.
            # Same reasoning as the serial loop in full_build: a failed write
            # is not a failed parse. Letting it propagate stops the update
            # before the freshness anchor is advanced, so the next run still
            # sees this file as changed.
            store_parsed(rel_path, nodes, edges, fhash)
            remaining_identity.discard(rel_path)
            parsed_files += 1
            total_nodes += len(nodes)
            total_edges += len(edges)
    else:
        # See full-build comment above for executor kind rationale.
        _prewarm_parser_probes(parser, still_to_parse)
        args_list = [(rel_path, str(repo_root)) for rel_path in still_to_parse]
        with _parse_executor(_MAX_PARSE_WORKERS) as executor:
            with closing(_bounded_parse_results(
                executor,
                args_list,
                max_outstanding=2 * _MAX_PARSE_WORKERS,
            )) as results:
                for item in results:
                    rel_path, nodes, edges, error, fhash = item
                    profile.record_result(item)
                    if error == _GRAMMAR_NOT_LOADED and not keeps_old_rows(rel_path, nodes):
                        error = None
                    if error:
                        logger.warning("Error parsing %s: %s", rel_path, error)
                        errors.append({"file": rel_path, "error": error})
                        continue
                    store_parsed(rel_path, nodes, edges, fhash)
                    remaining_identity.discard(rel_path)
                    parsed_files += 1
                    total_nodes += len(nodes)
                    total_edges += len(edges)

    error_files = {Path(error["file"]).as_posix() for error in errors}
    if parser_check.parses_differently:
        # Not the recorded parser, so the rows just stored are not the ones it
        # would store. Listed, the copy with that parser parses them again;
        # a build clears the list.
        already = set(parser_check.pending_files)
        stored_here = {Path(path).as_posix() for path in to_parse} - error_files
        if not stored_here <= already:
            parser_epoch.store_file_lists(
                store, pending=already | stored_here, failed=parser_check.failed_files,
            )
    # Only now: an update stopped before this point sees the same settings as
    # changed again. A file that failed above is retried as a pending dependent.
    if config_scope.record is not None:
        js_config_scope.save_record(store, config_scope.record)

    to_remove = sorted(set(missing_paths) | set(stale_files))
    _record_removed_files(
        repo_root, store, removed_before, to_remove, [*to_parse, *removed_back],
    )
    if to_remove:
        removed_files += remove_stored(to_remove)
    if listed_pending or failed_parser:
        # A file whose whole rows were just stored comes off both lists. A
        # forced file that failed again joins the failed list. A file with no
        # rows left (gone, forgotten or now ignored) has nothing out of date.
        rows_stored = {
            Path(path).as_posix() for path in to_parse if path not in edges_only
        } - error_files
        failed_now = {
            path for path in (failed_parser | (pending_parser & error_files)) - rows_stored
            if store.get_nodes_by_file(str(repo_root / path))
        }
        if listed_pending or failed_now != failed_parser:
            parser_epoch.store_file_lists(store, pending=(), failed=failed_now)

    # Remap surviving community IDs onto replacement nodes, drop orphan flow
    # rows, and remove community rows that no longer have any members.
    remap_community_assignments(store, community_by_qn)
    remap_flow_node_ids(store, flow_node_ids)
    purge_orphan_flow_data(store)
    purge_empty_communities(store)

    flow_entry_point_qns = sorted(cleared_entry_qns)
    communities_were_affected = (
        (bool(community_by_qn) and (parsed_files > 0 or bool(to_remove)))
        or bool(missing_paths)
        or bool(stale_files)
    )

    files_updated = parsed_files + removed_files
    if nested_upgrade or pending_nested:
        failed = {error["file"] for error in errors}
        store.set_metadata(_NESTED_SCOPE_METADATA_KEY, NESTED_SCOPE_IDENTITY_VERSION)
        store.set_metadata(
            _NESTED_SCOPE_PENDING_KEY, json.dumps(sorted(pending_nested & failed)),
        )
    if java_record_upgrade:
        store.set_metadata(_JAVA_RECORD_METADATA_KEY, JAVA_RECORD_IDENTITY_VERSION)
    if csharp_upgrade or pending_csharp or any(
        _has_extension(p, ".cs") for p in all_files
    ):
        store.set_metadata(_CSHARP_IDENTITY_METADATA_KEY, CSHARP_IDENTITY_VERSION)
        # A file whose grammar did not load stays listed only if it was listed
        # already, so its upgrade is not marked done. Listed for that alone, it
        # would wait on the same probe in every later update.
        store.set_metadata(_CSHARP_PENDING_METADATA_KEY, json.dumps(sorted(
            error["file"] for error in errors
            if _has_extension(error["file"], ".cs") and (
                error["error"] != _GRAMMAR_NOT_LOADED or error["file"] in pending_csharp
            )
        )))
    if identity_pending is not None and remaining_identity != identity_pending:
        _store_cpp_identity_pending(store, remaining_identity)
        store.commit()

    has_graph_changes = bool(files_updated or stale_files)
    candidate_paths = set(all_files) | set(stale_files) | missing_paths

    # Only re-run language-specific resolvers when the graph actually changed
    # and the relevant language files were involved.
    python_changed = has_graph_changes and any(
        _has_extension(path, ".py") for path in candidate_paths
    )
    python_stats = _run_python_resolver(store) if python_changed else None

    rescript_changed = has_graph_changes and any(
        _has_extension(rp, ".res", ".resi") for rp in all_files
    )
    rescript_stats = (
        _run_rescript_resolver(store) if rescript_changed else None
    )

    # Like python_changed above, include stale/missing paths so a deletion
    # that only surfaces through reconciliation still clears derived state
    # (e.g. virtual Spring Event nodes — issue #474).
    spring_changed = has_graph_changes and any(
        _has_extension(path, ".java") for path in candidate_paths
    )
    spring_stats = _run_spring_resolver(store) if spring_changed else None
    aop_stats = _run_aop_resolver(store) if spring_changed else None
    spring_event_stats = (
        _run_spring_event_resolver(store) if spring_changed else None
    )
    temporal_stats = _run_temporal_resolver(store) if spring_changed else None
    hcl_changed = has_graph_changes and any(
        _has_extension(rp, ".tf", ".hcl") for rp in all_files
    )
    hcl_stats = _run_hcl_resolver(store) if hcl_changed else None
    if has_graph_changes and any(
        _has_extension(path, ".yaml", ".yml") for path in candidate_paths
    ):
        _run_helm_resolver(store)
    # Project-only edits can rebind C# calls without reparsing a source file,
    # so a project file runs the resolver even when no source was stored.
    scoped_changed = any(
        (has_graph_changes and _has_extension(rp, ".php", ".rs", ".cs"))
        or _is_csharp_project(rp)
        for rp in candidate_paths
    )
    scoped_stats = _run_scoped_resolver(store, repo_root) if scoped_changed else None
    reparsed_py = [p for p in reparsed_paths if p.endswith(".py")]
    jedi_stats = (
        _run_jedi_enrichment(store, repo_root, files=reparsed_py, enrich=enrich)
        if reparsed_py else None
    )
    if files_updated and followed_dirs:
        _relink_stored_edges(store, repo_root, followed_dirs)
    # A stored change can make or break a doc link: a doc edited, or a symbol
    # a doc names added, renamed or removed. The pass checks only those docs
    # and the sections that cite those names, and writes only what changed.
    doc_link_stats = (
        _run_doc_links(
            store, **_doc_link_scope(store, doc_scope_paths, doc_symbols_before),
        )
        if has_graph_changes else None
    )
    if has_graph_changes or scoped_changed:
        _refresh_target_resolution(store)

    # Freshness follows what was stored. A file that failed to parse is
    # reported in ``errors`` and keeps its previous rows; it must not stop the
    # successfully stored files from being recorded as current, otherwise one
    # persistently failing file pins the anchor forever (every later update
    # re-diffs the same range, and a failed full build forces full rebuilds).
    # Explicit batches (watch mode, ``--base``) record HEAD when they stored
    # something; an explicit batch that stored nothing is not evidence that
    # the graph matches HEAD, so it keeps the old anchor.
    freshness_advanced = False
    if files_updated or authoritative_git_sync:
        updated_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        store.set_metadata_many({
            "last_updated": updated_at,
            "last_build_type": "incremental",
            # Older releases write the two keys above but not this one, so
            # the parser record can tell when one of them wrote rows since.
            parser_epoch.LAST_WRITE_KEY: updated_at,
        })
        if not remaining_identity:
            store.set_metadata(_CPP_IDENTITY_METADATA_KEY, CPP_IDENTITY_VERSION)
        # Same point as in ``full_build``: the changed files are stored, so a
        # kill from here leaves only derived data to rebuild.
        advance_to_postprocess_pending(store)
        if not keep_anchor:
            freshness_advanced = _store_vcs_metadata(repo_root, store)
        store.commit()

    # A file whose grammar did not load keeps its rows but is not retried:
    # that would wait on the same probe in every later run, up to the whole
    # load limit. A build parses it again once the grammar loads.
    failed_dependents = dependent_files & {
        error["file"] for error in errors if error["error"] != _GRAMMAR_NOT_LOADED
    }
    if failed_dependents != to_read:
        store.set_metadata(_DEPENDENTS_PENDING_KEY, json.dumps(sorted(failed_dependents)))

    if parsed_files >= 20 and hasattr(parser, "clear_caches"):
        parser.clear_caches(include_parsers=True, release_memory=(parsed_files >= 50))
    _PARSE_WORKER_STATE.__dict__.clear()
    if hasattr(store, "_invalidate_cache"):
        store._invalidate_cache()

    # The small-repository note only when this update parsed something, so a
    # hook that finds nothing to do stays quiet.
    build_summary = summarize(
        scope="changed",
        with_parser=changed_with_parser,
        no_parser=changed_no_parser,
        profile=profile,
        small=small_graph_size(store) if parsed_files else None,
    )
    return {
        "files_updated": files_updated,
        "total_nodes": total_nodes,
        "total_edges": total_edges,
        "changed_files": list(changed_files),
        "dependent_files": list(dependent_files),
        "stale_files_removed": len(stale_files),
        "flow_entry_point_qns": flow_entry_point_qns,
        "communities_were_affected": communities_were_affected,
        "errors": errors,
        "freshness_advanced": freshness_advanced,
        "python_resolution": python_stats,
        "rescript_resolution": rescript_stats,
        "spring_resolution": spring_stats,
        "aop_resolution": aop_stats,
        "event_resolution": spring_event_stats,
        "temporal_resolution": temporal_stats,
        "hcl_resolution": hcl_stats,
        "scoped_resolution": scoped_stats,
        "jedi_enrichment": jedi_stats,
        "config_changes": config_scope.changed,
        "doc_links": doc_link_stats,
        **({"identity_rebuild": True} if csharp_upgrade else {}),
        **({"build_summary": build_summary} if build_summary else {}),
    }


# ---------------------------------------------------------------------------
# Watch mode
# ---------------------------------------------------------------------------


_DEBOUNCE_SECONDS = 1


class _WatchDebouncer(threading.Thread):
    """Batch events until a quiet interval passes, then hand them on.

    The algorithm of watchdog 6.0.0's ``EventDebouncer``, with one change:
    the wait for a first event checks for queued events and for a stop
    under the condition lock before it sleeps.  watchdog's waits
    unconditionally, so an event or a stop that arrives between ``start()``
    and that first wait is notified to nobody and then slept on.  The
    observer starts before startup work, so that event can be the only one.
    """

    def __init__(self, interval: float, callback: Callable[[list[Any]], None]) -> None:
        super().__init__(name="crg-watch-debouncer", daemon=True)
        self._interval = interval
        self._callback = callback
        self._events: list[Any] = []
        self._stopping = False
        self._cond = threading.Condition()

    def handle_event(self, event: Any) -> None:
        with self._cond:
            self._events.append(event)
            self._cond.notify()

    def requeue(self, events: list[Any]) -> None:
        """Put a batch that could not be written back, ahead of newer events.

        The run loop then waits out one quiet interval and hands it on again,
        with the condition released, so a stop still gets through meanwhile.
        """
        with self._cond:
            self._events[:0] = events
            self._cond.notify()

    def stop(self) -> None:
        """Ask the thread to exit; events still queued are dropped, as in watchdog."""
        with self._cond:
            self._stopping = True
            self._cond.notify()

    def run(self) -> None:
        with self._cond:
            while True:
                while not self._events and not self._stopping:
                    self._cond.wait()
                if self._interval:
                    # Every further event restarts the quiet interval.
                    while not self._stopping:
                        if not self._cond.wait(timeout=self._interval):
                            break
                if self._stopping:
                    break
                events, self._events = self._events, []
                # Called with the condition held, as watchdog does: events
                # arriving meanwhile wait in handle_event for the next batch.
                self._callback(events)


def _raise_watch_update_errors(result: dict, context: str) -> None:
    """Fail the watch boundary when an incremental update reports errors.

    A file whose grammar did not load is only logged. It keeps any rows, and
    the cause is outside the repository, so stopping would only stop the
    watcher again on every start until the grammar loads.
    """
    errors = []
    for error in result.get("errors") or []:
        if error.get("error") == _GRAMMAR_NOT_LOADED:
            logger.warning(
                "%s: %s, so any graph rows were kept", error.get("file", "unknown"),
                _GRAMMAR_NOT_LOADED,
            )
        else:
            errors.append(error)
    if not errors:
        return
    details = "; ".join(
        f"{error.get('file', 'unknown')}: {error.get('error', 'unknown error')}"
        for error in errors
    )
    raise RuntimeError(f"{context} reported errors: {details}")


def _raise_watch_postprocess_warnings(result: object) -> None:
    """Treat structured post-processing warnings as a failed watch update.

    One warning is exempt: an explicit embedding refresh that found no index
    to refresh. The graph update itself succeeded and the post-processing step
    has already logged the notice, so the watch keeps running. A refresh that
    fails against an existing index still fails the update.
    """
    if not isinstance(result, dict):
        return
    from .embeddings import REFRESH_SKIPPED_WARNING

    warnings = [
        warning
        for warning in result.get("warnings") or []
        if warning != REFRESH_SKIPPED_WARNING
    ]
    if warnings:
        details = "; ".join(str(warning) for warning in warnings)
        raise RuntimeError(f"post-processing reported warnings: {details}")


# ---------------------------------------------------------------------------
# Watch scheduling and supervision
# ---------------------------------------------------------------------------

# A single recursive watch on the repository root makes the OS register one
# watch per directory in the tree — including every temp directory a build tool
# churns through inside ``target/`` or ``node_modules/``.  Planning the watches
# ourselves keeps ignored trees off the OS watch list entirely.  See: #811.
_WATCH_PLAN_DEPTH = env_int("CRG_WATCH_PLAN_DEPTH", 3)
_MAX_WATCH_SCHEDULES = env_int("CRG_MAX_WATCH_SCHEDULES", 24)
# Splitting a watch costs one watchdog emitter, so it has to buy more than it
# costs: an ignored tree is only worth excluding once it holds this many
# directories.  A lone ``__pycache__`` is not worth a thread; ``target/`` is.
_WATCH_SPLIT_MIN_DIRS = env_int("CRG_WATCH_SPLIT_MIN_DIRS", 4)
_WATCH_HEALTH_INTERVAL = env_float("CRG_WATCH_HEALTH_INTERVAL", 10.0)
_WATCH_STOP_TIMEOUT = 10.0
_WATCH_TICK_SECONDS = 1.0
_WATCH_LOCK_POLL_SECONDS = 0.25
# A failed recursive promotion is retried no more often than this. Each attempt
# walks the parent subtree and, on Linux, can leave a partly built inotify
# instance behind, so retrying every tick would consume the quota it waits for.
_PROMOTION_RETRY_SECONDS = 30.0
# Upper bound on the refused-watch record.  It is pruned of directories that no
# longer exist on every reconciliation tick, so reaching this cap means a tree
# that genuinely cannot be watched is larger than anyone will read; keeping the
# most recent refusals is more useful than keeping the first ones.
_MAX_UNWATCHED_TRACKED = env_int("CRG_MAX_UNWATCHED_TRACKED", 256)


def _watch_child_dirs(
    directory: Path,
    cache: dict[Path, list[Path]] | None = None,
) -> list[Path]:
    """Return the real (non-symlink) subdirectories of *directory*."""
    if cache is not None and directory in cache:
        return cache[directory]
    children = [directory / name for name, is_dir in _child_directories(directory) if is_dir]
    if cache is not None:
        cache[directory] = children
    return children


def _ignored_tree_weight(directory: Path, cap: int) -> int:
    """Count the directories inside an ignored tree, stopping at *cap*.

    Used to decide whether excluding the tree is worth a separate watch.  The
    count stops as soon as the cap is reached, so probing ``node_modules`` is
    barely more expensive than probing an empty ``__pycache__``.
    """
    if cap <= 0:
        return 0
    total = 1
    queue = [directory]
    while queue and total < cap:
        current = queue.pop()
        for name, is_dir in _child_directories(current):
            if not is_dir:
                continue
            total += 1
            if total >= cap:
                return total
            queue.append(current / name)
    return total


def _plan_watch_subtree(
    directory: Path,
    repo_root: Path,
    ignore_patterns: list[str],
    depth: int,
    max_depth: int,
    cache: dict[Path, list[Path]],
    split_threshold: int = _WATCH_SPLIT_MIN_DIRS,
) -> tuple[bool, list[tuple[Path, bool]]]:
    """Plan the watches covering *directory*.

    Returns ``(clean, plan)``.  ``clean`` means nothing below *directory*
    within *max_depth* is worth excluding, in which case a single recursive
    watch covers it.  Otherwise the directory is watched non-recursively and
    each surviving child is planned in turn, so the ignored subtree is never
    handed to the OS at all.
    """
    ignored_weight = 0
    kept: list[Path] = []
    for child in _watch_child_dirs(directory, cache):
        if _should_ignore(child.relative_to(repo_root).as_posix(), ignore_patterns):
            if ignored_weight < split_threshold:
                ignored_weight += _ignored_tree_weight(child, split_threshold - ignored_weight)
        else:
            kept.append(child)
    clean = ignored_weight < split_threshold
    if depth >= max_depth:
        if clean:
            return True, [(directory, True)]
        return False, [(directory, False)] + [(child, True) for child in kept]
    child_plans: list[tuple[Path, bool]] = []
    for child in kept:
        child_clean, child_plan = _plan_watch_subtree(
            child, repo_root, ignore_patterns, depth + 1, max_depth, cache, split_threshold
        )
        clean = clean and child_clean
        child_plans.extend(child_plan)
    if clean:
        return True, [(directory, True)]
    return False, [(directory, False)] + child_plans


def _plan_watch_paths(
    repo_root: Path,
    ignore_patterns: list[str],
    max_depth: int = _WATCH_PLAN_DEPTH,
    max_schedules: int = _MAX_WATCH_SCHEDULES,
    split_threshold: int = _WATCH_SPLIT_MIN_DIRS,
) -> list[tuple[Path, bool]]:
    """Return the ``(path, recursive)`` watches that cover the repo.

    Deeper plans exclude more ignored trees but cost one watchdog emitter each,
    so an over-budget plan is retried at a shallower depth before falling back
    to the single recursive root watch.
    """
    plan, _ = _plan_watch_paths_with_status(
        repo_root, ignore_patterns, max_depth, max_schedules, split_threshold
    )
    return plan


def _plan_watch_paths_with_status(
    repo_root: Path,
    ignore_patterns: list[str],
    max_depth: int = _WATCH_PLAN_DEPTH,
    max_schedules: int = _MAX_WATCH_SCHEDULES,
    split_threshold: int = _WATCH_SPLIT_MIN_DIRS,
) -> tuple[list[tuple[Path, bool]], bool]:
    """Return the watch plan and whether the budget fallback was required."""
    cache: dict[Path, list[Path]] = {}
    for depth in range(max(1, max_depth), 0, -1):
        _, plan = _plan_watch_subtree(
            repo_root, repo_root, ignore_patterns, 0, depth, cache, split_threshold
        )
        if len(plan) <= max(1, max_schedules):
            return plan, False
    logger.warning(
        "%s needs more than %d watches to skip its ignored trees; "
        "falling back to one recursive watch (raise CRG_MAX_WATCH_SCHEDULES to split it)",
        repo_root,
        max_schedules,
    )
    return [(repo_root, True)], True


def _run_time_boxed(operation: Callable[[], Any], description: str, timeout: float = 10.0) -> None:
    """Run *operation* on a throwaway thread so a wedged watcher cannot hang exit.

    Watchdog's teardown joins its emitter threads, and the whole point of this
    module's health check is that one of those threads may be stuck.  Every
    watchdog thread is a daemon thread, so abandoning the join is safe.
    """

    def _call() -> None:
        try:
            operation()
        except Exception as exc:  # noqa: BLE001 - teardown must not mask the real error
            logger.debug("%s failed: %s", description, exc)

    thread = threading.Thread(target=_call, name="crg-watch-teardown", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        logger.warning(
            "%s did not finish in %.0fs; leaving it to process exit", description, timeout
        )


def _watch_health_path(repo_root: Path) -> Path | None:
    """Where this watcher publishes its health, or None if that is unavailable."""
    try:
        from .daemon import watch_health_path

        return watch_health_path(repo_root)
    except Exception as exc:  # noqa: BLE001 - health reporting is best-effort
        logger.debug("Watcher health reporting disabled: %s", exc)
        return None


def _watch_identity(path: str | Path) -> tuple[int, int, float] | None:
    """Identify a directory by inode, not by name.

    ``rm -rf src && mkdir src`` leaves the path spelled exactly as before while
    the watch on it is dead, so a name is not an identity.  ``st_birthtime``
    joins the tuple where the platform has it (macOS, Windows), which catches
    the recreated directory that happens to reuse an inode.
    """
    try:
        status = os.stat(path)
    except OSError:
        return None
    return (status.st_dev, status.st_ino, float(getattr(status, "st_birthtime", 0.0)))


class _WatchEntry(NamedTuple):
    """One scheduled watch: the watchdog handle and the directory it covers."""

    handle: Any
    identity: tuple[int, int, float] | None


class _WatchSupervisor:
    """Owns the observer's watches and reports whether they still work.

    Three jobs, all deliberately cheap:

    * schedule only the directories that survive the ignore patterns, so the OS
      never registers a watch inside an ignored tree;
    * adopt directories created later underneath a non-recursive watch, and
      notice when a watched directory has been replaced by a new one wearing
      the same name;
    * notice a dead watchdog thread and publish watcher health, so a stalled
      watcher stops looking healthy to ``crg-daemon status``.
    """

    def __init__(
        self,
        observer: Any,
        repo_root: Path,
        ignore_patterns: list[str],
        health_path: Path | None = None,
        max_schedules: int = _MAX_WATCH_SCHEDULES,
    ) -> None:
        self._observer = observer
        # One boundary resolves the path.  ``--repo .`` stays relative all the
        # way down from the CLI, and a relative root would make every
        # ``relative_to`` on an absolute event path raise.
        self._repo_root = Path(os.path.abspath(repo_root))
        self._ignore_patterns = ignore_patterns
        self._health_path = health_path
        self._max_schedules = max(1, max_schedules)
        self._handler: Any = None
        self._watches: dict[str, _WatchEntry] = {}
        # Followed symlinked folders outside the repository (#269). Kept apart
        # from the repository plan, which would otherwise release them.
        self._extra: dict[str, _WatchEntry] = {}
        self._shallow: set[str] = set()
        self._live_threads: dict[int, threading.Thread] = {}
        self._repaired_roots: set[str] = set()
        self._replan_requested = False
        self._replan_retry_at = 0.0
        self._ignored_boundaries: dict[str, bool] = {}
        self._degraded = False
        self._promotion_failed = False
        # Directories the OS refused to watch (inotify ENOSPC, the watch
        # budget in #811).  Losing coverage quietly is the worst thing a
        # watcher can do, so this record feeds `degraded` and, when it swallows
        # everything, ends the process.  A dict, not a set, because it is
        # bounded by age as well as by existence: refusals are only ever
        # dropped on a successful reschedule or an explicit release, and a
        # directory that was refused and then deleted — a build tree recreated
        # on every run — would otherwise be remembered, and published to the
        # health file, for as long as the daemon lives.  Path -> wall-clock
        # time of the most recent refusal, newest last.
        self._unwatched: dict[str, float] = {}
        self._refused_to_index: list[str] = []
        self._promotion_retry_at: dict[str, float] = {}
        self._last_health_write = 0.0
        self._last_health_state: tuple[bool, bool, tuple[str, ...]] | None = None
        self._started_at = time.time()
        self._token = f"{os.getpid()}.{uuid.uuid4().hex[:8]}"

    # -- scheduling -----------------------------------------------------

    @property
    def watched_paths(self) -> list[str]:
        return sorted(self._watches)

    @property
    def degraded(self) -> bool:
        """True for coarser coverage, a failed promotion, or a refused watch."""
        return self._degraded or self._promotion_failed or bool(self._unwatched)

    @property
    def unwatched_paths(self) -> list[str]:
        """Directories the OS refused to watch, so they are not covered."""
        return sorted(self._unwatched)

    def attach(self, observer: Any) -> None:
        """Bind the observer that the watches are scheduled on."""
        self._observer = observer

    def schedule_initial(self, handler: Any) -> None:
        """Schedule the planned watches for *handler*."""
        self._handler = handler
        plan, fallback = _plan_watch_paths_with_status(
            self._repo_root,
            self._ignore_patterns,
            max_schedules=self._max_schedules,
        )
        self._degraded = fallback
        for path, recursive in plan:
            self._schedule(path, recursive=recursive)
        self._remember_ignored_boundaries()
        logger.info(
            "Watching %d path(s) under %s; ignored trees are never registered",
            len(self._watches),
            self._repo_root,
        )

    def _schedule(self, path: Path, *, recursive: bool) -> None:
        key = str(path)
        if key in self._watches:
            return
        try:
            handle = self._observer.schedule(self._handler, key, recursive=recursive)
        except OSError as exc:
            # Recording the loss is the whole point.  Swallowing the OSError
            # here (inotify's ENOSPC when the OS watch budget is exhausted)
            # left the supervisor watching nothing while `report_health`
            # published observer_alive=true, degraded=false and `crg-daemon
            # status` printed "ok" — blind, and claiming otherwise.
            # `_promote_to_recursive` already marked itself degraded on the
            # same failure; this path did not.
            self._note_unwatched(key)
            logger.warning(
                "Could not watch %s: %s — coverage of that directory is lost", key, exc
            )
            return
        self._unwatched.pop(key, None)
        self._watches[key] = _WatchEntry(handle, _watch_identity(key))
        if recursive:
            self._shallow.discard(key)
        else:
            self._shallow.add(key)

    def sync_extra_roots(self, roots: set[str]) -> None:
        """Keep one recursive watch on each followed folder outside the repo.

        Events inside such a folder arrive under its real path; the handler
        turns them into an update of the files stored under the link.
        """
        if self._handler is None:  # pragma: no cover - never scheduled
            return
        for key in sorted(self._extra):
            entry = self._extra[key]
            if key in roots and entry.identity == _watch_identity(key):
                continue
            del self._extra[key]
            _run_time_boxed(
                partial(self._observer.unschedule, entry.handle),
                f"unschedule {key}",
                timeout=_WATCH_STOP_TIMEOUT,
            )
        for key in sorted(roots - set(self._extra)):
            try:
                handle = self._observer.schedule(self._handler, key, recursive=True)
            except OSError as exc:
                logger.warning(
                    "Could not watch followed folder %s: %s — changes in it are "
                    "picked up by the next update",
                    key, exc,
                )
                continue
            self._extra[key] = _WatchEntry(handle, _watch_identity(key))

    def request_replan(self) -> None:
        """Reconsider the plan after a directory change seen by watchdog."""
        self._replan_requested = True

    def _remember_ignored_boundaries(self) -> None:
        boundaries: dict[str, bool] = {}
        for parent in self._shallow:
            for child in _watch_child_dirs(Path(parent)):
                relative = Path(child).relative_to(self._repo_root).as_posix()
                if _should_ignore(relative, self._ignore_patterns):
                    boundaries[str(child)] = (
                        _ignored_tree_weight(child, _WATCH_SPLIT_MIN_DIRS)
                        >= _WATCH_SPLIT_MIN_DIRS
                    )
        self._ignored_boundaries = boundaries

    def _replan_if_requested(self) -> None:
        if not self._replan_requested:
            return
        if time.monotonic() < self._replan_retry_at:
            # Still cooling down after a refusal: the old plan stays in place
            # and health keeps reporting it.
            self._promotion_failed = True
            return
        self._replan_requested = False
        plan, fallback = _plan_watch_paths_with_status(
            self._repo_root,
            self._ignore_patterns,
            max_schedules=self._max_schedules,
        )
        if fallback and self._watches:
            # Nothing fits the budget. What is installed already covers the
            # repository, and a root watch would hand every ignored tree back.
            self._remember_ignored_boundaries()
            return
        desired = {str(path): recursive for path, recursive in plan}
        current = {path: path not in self._shallow for path in self._watches}
        provisional: list[tuple[str, Any, bool]] = []
        try:
            # Keep the current plan installed until every new or replacement
            # registration succeeds.  A failed registration must not turn a
            # working parent watch into a coverage gap for its descendants.
            for planned_path, recursive in plan:
                key = str(planned_path)
                if key in current and desired[key] == current[key]:
                    continue
                if key in current and desired[key] != current[key]:
                    continue
                handle = self._observer.schedule(self._handler, key, recursive=recursive)
                provisional.append((key, handle, recursive))
            for planned_path, recursive in plan:
                key = str(planned_path)
                if key not in current or desired[key] == current[key]:
                    continue
                handle = self._observer.schedule(self._handler, key, recursive=recursive)
                provisional.append((key, handle, recursive))
        except OSError as exc:
            logger.warning(
                "Could not apply watch replan; keeping existing watches and retrying "
                "in %.0fs: %s",
                _PROMOTION_RETRY_SECONDS,
                exc,
            )
            for key, handle, _ in provisional:
                _run_time_boxed(
                    partial(self._observer.unschedule, handle),
                    f"rollback watch registration {key}",
                    timeout=_WATCH_STOP_TIMEOUT,
                )
            # Nothing else asks again on a quiet repository.
            self._replan_requested = True
            self._replan_retry_at = time.monotonic() + _PROMOTION_RETRY_SECONDS
            self._promotion_failed = True
            return

        for current_path in current:
            if current_path not in desired or desired[current_path] != current[current_path]:
                self._release_directory(current_path)
        for key, handle, recursive in provisional:
            self._watches[key] = _WatchEntry(handle, _watch_identity(key))
            if recursive:
                self._shallow.discard(key)
            else:
                self._shallow.add(key)
        # The plan in place is now exactly the one asked for, and every watch in
        # it was accepted, so nothing from an earlier plan is still outstanding.
        self._replan_retry_at = 0.0
        self._degraded = fallback
        self._unwatched.clear()
        self._promotion_retry_at.clear()
        self._remember_ignored_boundaries()

    def rewatch_all(self) -> bool:
        """Re-attempt the whole watch plan after a total loss of coverage.

        An exhausted OS watch budget is often transient — the build tool that
        consumed it finishes, or the user raises the limit — so a watcher that
        ended up watching nothing tries once more before giving up.  Returns
        True when at least one watch is live afterwards.
        """
        if self._handler is None:  # pragma: no cover - never scheduled
            return False
        self._promotion_retry_at.clear()
        plan = _plan_watch_paths(
            self._repo_root,
            self._ignore_patterns,
            max_schedules=self._max_schedules,
        )
        for path, recursive in plan:
            self._schedule(path, recursive=recursive)
        self._prune_unwatched()
        if self._watches:
            logger.warning(
                "Re-established %d watch(es) on %s after a total loss of coverage",
                len(self._watches),
                self._repo_root,
            )
        return bool(self._watches)

    def sync_watches(
        self, *, ignore_patterns: list[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        """Reconcile the watches under every non-recursive watch.

        Returns ``(adopted, vanished)`` as absolute paths, so the caller can
        index a directory that appeared and reconcile one that disappeared.

        Directory events cannot be used for this.  macOS drops every directory
        event for a child of a non-recursive watch (``FSEventsEmitter.
        _is_recursive_event``), so a brand-new top-level directory — or one
        recreated by ``rm -rf src && mkdir src`` — would never be noticed and
        would stay unindexed forever.  One ``scandir`` per non-recursive watch
        per tick (typically one or two) is nothing next to the thousands of
        kernel watches this planning saves, and it cannot go blind.
        """
        # Batch processing publishes a fresh list; scheduling remains on this
        # thread so adoption cannot race against liveness or watch promotion.
        previous_patterns = self._ignore_patterns
        if ignore_patterns is not None:
            self._ignore_patterns = ignore_patterns
        adopted: list[str] = []
        vanished: list[str] = []
        self._promotion_failed = False
        for parent in sorted(self._shallow):
            present = {
                name for name, is_dir in _child_directories(Path(parent)) if is_dir
            }
            for name in sorted(present):
                candidate_path = Path(parent) / name
                relative = candidate_path.relative_to(self._repo_root).as_posix()
                if _should_ignore(relative, self._ignore_patterns):
                    above_threshold = (
                        _ignored_tree_weight(candidate_path, _WATCH_SPLIT_MIN_DIRS)
                        >= _WATCH_SPLIT_MIN_DIRS
                    )
                    key = str(candidate_path)
                    if self._ignored_boundaries.get(key, False) != above_threshold:
                        self.request_replan()
                    self._ignored_boundaries[key] = above_threshold
            for child in sorted(self._children_of(parent)):
                if os.path.basename(child) not in present:
                    self._release_directory(child)
                    vanished.append(child)
                elif self._watches[child].identity != _watch_identity(child):
                    # Same name, different directory: the watch on it died with
                    # the old inode.  Release it now so the loop below adopts
                    # the replacement, instead of mistaking it for a corpse.
                    logger.info("Directory %s was replaced; re-watching it", child)
                    self._release_directory(child)
                    vanished.append(child)
            for name in sorted(present):
                if parent not in self._shallow:
                    # A promotion replaced this parent with one recursive
                    # watch, which already covers everything below it.
                    break
                candidate = os.path.join(parent, name)
                if candidate in self._watches:
                    continue
                newly_included = (
                    previous_patterns is not self._ignore_patterns
                    and _should_ignore(
                        Path(candidate).relative_to(self._repo_root).as_posix(),
                        previous_patterns,
                    )
                )
                refused_before = candidate in self._unwatched
                if self._adopt_directory(candidate, required=newly_included):
                    adopted.append(candidate)
                elif candidate in self._unwatched and not refused_before:
                    self._refused_to_index.append(candidate)
        self._prune_unwatched()
        self._replan_if_requested()
        return adopted, vanished

    def take_refused_to_index(self) -> list[str]:
        """Directories newly refused a watch, whose files still need indexing.

        Each is returned once. The watch is retried every tick, and re-reading
        the tree on every retry would pass for live events in watcher health.
        """
        paths, self._refused_to_index = self._refused_to_index, []
        return paths

    def _note_unwatched(self, key: str) -> None:
        """Record a directory the OS refused, newest last, and bound the record."""
        self._unwatched.pop(key, None)
        self._unwatched[key] = time.time()
        while len(self._unwatched) > _MAX_UNWATCHED_TRACKED:
            self._unwatched.pop(next(iter(self._unwatched)))

    def _prune_unwatched(self) -> None:
        """Forget refusals for directories that are no longer there.

        A refused directory never enters ``_watches``, so neither a successful
        reschedule nor ``_release_directory`` ever reaches it once it is
        deleted.  Without this the record only grows: ``degraded`` stays true
        for the daemon's whole lifetime over directories that do not exist,
        and ``crg-daemon status`` keeps reporting a gap nobody can close.
        """
        for path in [p for p in self._unwatched if not os.path.isdir(p)]:
            self._unwatched.pop(path, None)

    def _children_of(self, parent: str) -> list[str]:
        """Watched paths directly underneath *parent*."""
        return [path for path in self._watches if os.path.dirname(path) == parent]

    def _descendants_of(self, parent: str) -> list[str]:
        """Watched paths anywhere underneath *parent*, at any depth."""
        prefix = parent.rstrip(os.sep) + os.sep
        return [path for path in self._watches if path.startswith(prefix)]

    def _adopt_directory(self, candidate: str, *, required: bool = False) -> bool:
        """Watch a directory that appeared under a non-recursive watch.

        Planned the same way startup plans the repository: a module arriving
        from a branch switch must not hand its ``node_modules`` and ``target``
        straight back to the OS, which is the exposure #811 is about.
        """
        try:
            relative = Path(candidate).relative_to(self._repo_root).as_posix()
        except ValueError:
            return False
        if _should_ignore(relative, self._ignore_patterns):
            logger.debug("Not watching ignored directory %s", relative)
            return False
        plan = self._affordable_plan(Path(candidate))
        if plan is None:
            # Promoting the parent — often the repository root — hands every
            # ignored tree under it back to the OS, which is the condition
            # #811 is about.  It is the last resort, never the first.
            promoted = self._promote_to_recursive(os.path.dirname(candidate))
            if required and not promoted:
                raise RuntimeError(f"Cannot watch newly included directory: {candidate}")
            return promoted
        for path, recursive in plan:
            self._schedule(path, recursive=recursive)
            if required and str(path) not in self._watches:
                raise RuntimeError(f"Cannot watch newly included directory: {path}")
        if candidate not in self._watches:
            # Refused, and recorded in _unwatched. The next tick tries again,
            # so this is not an adoption yet.
            return False
        logger.info("Watching new directory %s (%d watch(es))", relative, len(plan))
        return True

    def _affordable_plan(self, directory: Path) -> list[tuple[Path, bool]] | None:
        """The most selective plan for *directory* that fits the budget.

        Mirrors :func:`_plan_watch_paths`: try the deepest split first, then
        shallower ones, then a single recursive watch on the directory itself.
        Only when even one slot is unavailable does the caller fall back to
        promoting the parent.
        """
        cache: dict[Path, list[Path]] = {}
        available = self._max_schedules - len(self._watches)
        if available <= 0:
            return None
        for depth in range(max(1, _WATCH_PLAN_DEPTH), 0, -1):
            _, plan = _plan_watch_subtree(
                directory, self._repo_root, self._ignore_patterns, 0, depth, cache
            )
            if len(plan) <= available:
                return plan
        # One recursive watch still filters every other directory in the repo.
        return [(directory, True)]

    def _promote_to_recursive(self, parent: str) -> bool:
        """Replace the filtered plan only after its recursive watch is live."""
        retry_at = self._promotion_retry_at.get(parent)
        if retry_at is not None and time.monotonic() < retry_at:
            # Still inside the cool-down from the last failure: coverage stays
            # as it is and health keeps reporting the gap.
            self._promotion_failed = True
            return False
        # Watchdog distinguishes handles by both path and recursive flag. Bypass
        # _schedule's path-only dedup so both parent watches can coexist briefly.
        try:
            handle = self._observer.schedule(self._handler, parent, recursive=True)
        except OSError as exc:
            self._promotion_failed = True
            self._promotion_retry_at[parent] = time.monotonic() + _PROMOTION_RETRY_SECONDS
            logger.warning(
                "Could not promote watch on %s; keeping existing watches and retrying "
                "in %.0fs: %s",
                parent,
                _PROMOTION_RETRY_SECONDS,
                exc,
            )
            return False
        self._promotion_retry_at.pop(parent, None)
        for path in [parent, *self._descendants_of(parent)]:
            self._release_directory(path)
        self._watches[parent] = _WatchEntry(handle, _watch_identity(parent))
        self._degraded = True
        logger.warning(
            "Watch budget of %d reached; watching %s recursively instead — ignored "
            "trees under it are watched again. Raise CRG_MAX_WATCH_SCHEDULES to "
            "keep filtering.",
            self._max_schedules,
            parent,
        )
        return True

    def _release_directory(self, path: str) -> None:
        entry = self._watches.pop(path, None)
        self._shallow.discard(path)
        self._repaired_roots.discard(path)
        # A directory we deliberately let go is not a coverage gap.
        self._unwatched.pop(path, None)
        if entry is None:
            return
        # unschedule() joins the emitter thread with no timeout, and a wedged
        # emitter is the very thing this class exists to survive.
        _run_time_boxed(
            lambda: self._observer.unschedule(entry.handle),
            f"unschedule {path}",
            timeout=_WATCH_STOP_TIMEOUT,
        )

    # -- liveness -------------------------------------------------------

    def _watchdog_threads(self) -> list[tuple[threading.Thread, str | None]]:
        """Every thread the observer depends on, with the root it watches.

        The dispatcher, each emitter, and any reader thread an emitter owns
        (inotify keeps its buffer thread there) can die on their own; the
        process survives all three, which is what makes the failure silent.
        """
        threads: list[tuple[threading.Thread, str | None]] = []
        observer = self._observer
        if isinstance(observer, threading.Thread):
            threads.append((observer, None))
        try:
            emitters = list(getattr(observer, "emitters", ()) or ())
        except TypeError:  # a stub or mock observer — nothing to inspect
            return threads
        for emitter in emitters:
            root = getattr(getattr(emitter, "watch", None), "path", None)
            root = root if isinstance(root, str) else None
            if isinstance(emitter, threading.Thread):
                threads.append((emitter, root))
            try:
                members = list(vars(emitter).values())
            except TypeError:
                continue
            threads.extend(
                (member, root)
                for member in members
                if isinstance(member, threading.Thread) and member is not emitter
            )
        return threads

    def check_liveness(self) -> tuple[list[str], list[str]]:
        """Return ``(dead_thread_names, repaired_roots)``.

        A thread that stopped is only a death if the watch it belonged to is
        still the live watch for a directory that is still the same directory.
        Three things are deliberately not deaths:

        * a thread not yet started — an emitter caught between construction
          and start is not a corpse;
        * a thread whose watch we have already released, or whose root is gone.
          Both backends stop an emitter when its own root disappears, so a
          plain ``rm -rf lib/`` would otherwise exit the watcher, and the
          daemon would restart it every 30s forever;
        * a thread whose root has been replaced since we scheduled it.
          ``rm -rf src && mkdir src`` inside one tick leaves the name in place
          but kills the watch, and calling that a death both exits the process
          and loses the recreated directory's contents.

        The remaining case — the watch is current, the directory is the same
        one, and its thread died anyway — is repaired once per root by
        rescheduling it, so an inode the filesystem handed straight back does
        not cost a restart.  A second death of the same root is reported, and
        the caller exits: that is #811's crash, and it must stay loud.
        """
        dead: list[str] = []
        repaired: list[str] = []
        still_present: dict[int, threading.Thread] = {}
        for thread, root in self._watchdog_threads():
            key = id(thread)
            if thread.is_alive():
                still_present[key] = thread
                continue
            # Thread.ident survives termination, so a thread that started
            # and died before our first tick still counts as a death (#891).
            if key not in self._live_threads and thread.ident is None:
                continue
            if root is None:
                dead.append(thread.name)
                continue
            entry = self._watches.get(root)
            if entry is None:
                logger.debug("Watch on %s was already released; not a death", root)
                continue
            if entry.identity != _watch_identity(root):
                logger.info(
                    "Watch root %s is gone or replaced; not a death — sync_watches "
                    "releases the stale watch and adopts the replacement",
                    root,
                )
                continue
            if root in self._repaired_roots:
                dead.append(thread.name)
                continue
            logger.warning(
                "Watch on %s stopped while the directory is still there; "
                "rescheduling it once before giving up",
                root,
            )
            recursive = root not in self._shallow
            self._release_directory(root)  # also clears the repair mark
            self._schedule(Path(root), recursive=recursive)
            if root not in self._watches:
                # Rescheduling failed — ENOSPC from inotify is the very trigger
                # behind #811 — so the directory is now unwatched.  That is a
                # loss of coverage, and the one thing it must not do is pass
                # quietly as a repair.
                logger.error("Could not reschedule the watch on %s", root)
                dead.append(thread.name)
                continue
            self._repaired_roots.add(root)
            repaired.append(root)
        self._live_threads = still_present
        return dead, repaired

    # -- health reporting ------------------------------------------------

    def report_health(
        self,
        *,
        observer_alive: bool,
        last_event_at: float | None = None,
        events_seen: int = 0,
        dead_threads: tuple[str, ...] = (),
        phase: str = "watching",
        force: bool = False,
    ) -> None:
        """Publish watcher health, rate-limited to one write per interval."""
        if self._health_path is None:
            return
        now = time.time()
        state = (observer_alive, self.degraded, tuple(dead_threads))
        if (
            not force
            and state == self._last_health_state
            and now - self._last_health_write < _WATCH_HEALTH_INTERVAL
        ):
            return
        payload = {
            "repo": str(self._repo_root),
            "pid": os.getpid(),
            "started_at": self._started_at,
            "updated_at": now,
            "observer_alive": observer_alive,
            "last_event_at": last_event_at,
            "events_seen": events_seen,
            "watched_paths": len(self._watches),
            "dead_threads": list(dead_threads),
            "degraded": self.degraded,
            "failed_paths": self.unwatched_paths,
            "phase": phase,
        }
        try:
            self._health_path.parent.mkdir(parents=True, exist_ok=True)
            # Unique per writer, not per process: two supervisors in one
            # process would otherwise race on the same temp file and hand a
            # reader a torn document.
            temporary = self._health_path.with_name(f"{self._health_path.name}.{self._token}.tmp")
            temporary.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(temporary, self._health_path)
        except OSError as exc:
            logger.debug("Could not write watcher health to %s: %s", self._health_path, exc)
            return
        self._last_health_write = now
        self._last_health_state = state

    def clear_health(self) -> None:
        """Remove the health file on a clean shutdown."""
        if self._health_path is None:
            return
        try:
            self._health_path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - best-effort cleanup
            pass


def _has_extension(path: str, *extensions: str) -> bool:
    """Does *path* have one of *extensions*, in upper or lower case?

    ``CodeParser.detect_language`` ignores case, so ``Item.CS`` is C# too (#1358).
    """
    return path.lower().endswith(extensions)


def _is_csharp_project(relative_path: str) -> bool:
    """A ``.csproj`` decides C# project ownership, so it rebinds calls (#964)."""
    return _has_extension(relative_path, ".csproj")


def _event_only_touches(event: Any, target: Path) -> bool:
    """True when every path *event* names is *target*, however it is spelled."""
    paths = [
        os.fsdecode(path)
        for path in (event.src_path, getattr(event, "dest_path", ""))
        if path
    ]
    if not paths or any(os.path.basename(path) != target.name for path in paths):
        return False
    wanted = os.path.normcase(os.path.realpath(target))
    return all(os.path.normcase(os.path.realpath(path)) == wanted for path in paths)


def _event_only_touches_notes(event: Any, directory: Path) -> bool:
    """True when every path *event* names is a pending-update note in *directory*."""
    paths = [
        os.fsdecode(path)
        for path in (event.src_path, getattr(event, "dest_path", ""))
        if path
    ]
    if not paths or not all(is_pending_note(path) for path in paths):
        return False
    wanted = os.path.normcase(os.path.realpath(directory))
    return all(
        os.path.normcase(os.path.realpath(os.path.dirname(path))) == wanted for path in paths
    )


def _holds_symlink(directory: Path, relative: str, ignore_patterns: list[str]) -> bool:
    """Return whether a symlink that is not ignored sits below *directory*."""
    for current, dirnames, filenames in os.walk(directory):
        current_rel = Path(relative, os.path.relpath(current, directory)).as_posix()
        kept = []
        for name in [*dirnames, *filenames]:
            entry_rel = f"{current_rel}/{name}"
            if _should_ignore(entry_rel, ignore_patterns):
                continue
            if os.path.islink(os.path.join(current, name)):
                return True
            if name in dirnames:
                kept.append(name)
        dirnames[:] = kept
    return False


def _create_watch_handler(
    repo_root: Path,
    store: GraphStore,
    on_files_updated: Optional[Callable],
    on_directory_changed: Optional[Callable[[], None]] = None,
    follow_symlinks: bool | None = None,
):
    """Create the debounced watchdog handler for one repository."""
    from watchdog.events import FileSystemEvent, FileSystemEventHandler

    ignore_patterns = _load_ignore_patterns(repo_root)
    parser = _get_code_parser_cls()(repo_root)
    lexical_root = Path(os.path.abspath(repo_root))
    resolved_root = lexical_root.resolve()
    manifest_names = set().union(*NESTED_OUTPUT_DIR_MARKERS.values())
    follow = follow_symlinks_enabled(follow_symlinks)

    class WatchBatchProcessor:
        def __init__(self) -> None:
            # Followed symlinked folders, known before any of them can go:
            # once a link is deleted nothing on disk says it was one.
            self.followed_links: set[str] = set()
            # Followed folders outside the repository. The OS reports their
            # changes under their real paths, so the supervisor watches them
            # on top of the repository.
            self.outside_roots: set[str] = set()
            # Followed folders inside the repository, by their own path.
            self.inside_roots: set[str] = set()
            if follow:
                self._remember_followed()
            self.failure: BaseException | None = None
            self.last_event_at: float | None = None
            self.events_seen: int = 0
            # Every graph write this watcher makes holds this lock: event
            # batches here, and startup reconciliation and post-processing in
            # watch().  The store's one connection cannot take two writers.
            self.lock = threading.Lock()
            # The same again across processes, taken per batch: a watcher lives
            # for days, and holding this throughout would stop every build.
            self.write_lock = WriteLock(store.db_path)
            # The pending-update notes this watcher left while another writer
            # held the lock, and what they named (None: a rescan). A batch
            # that waits is retried every debounce, and must not leave a new
            # note each time.
            self.notes: list[Path] = []
            self.noted: set[str] | None = set()

        def _relative_path(self, path: str, *, apply_ignores: bool = True) -> str | None:
            candidate = Path(os.path.abspath(path))
            try:
                relative = candidate.relative_to(lexical_root)
            except ValueError:
                return None
            try:
                existing = candidate
                while not existing.exists() and existing != lexical_root:
                    existing = existing.parent
                existing.resolve().relative_to(resolved_root)
                if any(
                    component.is_symlink()
                    for component in [
                        lexical_root / Path(*relative.parts[:index])
                        for index in range(1, len(relative.parts) + 1)
                    ]
                ):
                    return None
            except ValueError:
                return None
            except OSError as exc:
                # A path the OS cannot stat — a component past NAME_MAX, a
                # broken mount — is nothing the graph can hold. Drop the event
                # the way an ignored one is dropped instead of letting the error
                # reach process() and end the watch loop (#897).
                logger.debug("Skipping unstattable watch path %s: %s", path[:120], exc)
                return None
            if apply_ignores and _should_ignore(str(relative), ignore_patterns):
                return None
            return str(relative)

        def _refresh_ignore_patterns(
            self, events: list[FileSystemEvent],
        ) -> tuple[int, set[str]]:
            nonlocal ignore_patterns
            # Only metadata/topology changes invalidate the bounded module scan.
            # The normal source-edit path reads the explicit rules and uses cache.
            invalidate = False
            for event in events:
                for path in (event.src_path, getattr(event, "dest_path", "")):
                    if not path:
                        continue
                    relative = self._relative_path(os.fsdecode(path), apply_ignores=False)
                    if relative is None:
                        continue
                    # An inferred future output directory can instead become a
                    # regular source file. Recheck only that exact reserved path;
                    # explicit exclusions still apply when the rules reload.
                    output_became_file = (
                        not event.is_directory
                        and event.event_type in {"created", "moved"}
                        and Path(relative).name in NESTED_OUTPUT_DIR_MARKERS
                        and f"/{Path(relative).as_posix()}/**" in ignore_patterns
                        and (repo_root / relative).is_file()
                    )
                    if output_became_file or relative == ".code-review-graphignore" or (
                        not _should_ignore(relative, ignore_patterns)
                        and (
                            (
                                event.is_directory
                                and event.event_type in {"created", "deleted", "moved"}
                            )
                            or Path(relative).name in manifest_names
                            or Path(relative).name.endswith(".gemspec")
                        )
                    ):
                        invalidate = True
            if invalidate:
                clear_nested_ignore_cache(repo_root)
            refreshed = _load_ignore_patterns(repo_root)
            if set(refreshed) == set(ignore_patterns):
                return 0, set()
            previous = ignore_patterns
            ignore_patterns = refreshed
            _assert_graph_matches_root(repo_root, store)
            newly_included = set()
            if set(previous) - set(refreshed):
                # Relaxed exclusions need an inventory, even without source events.
                # Only previously excluded files join this batch's update inputs.
                newly_included = {
                    path for path in collect_all_files(repo_root, follow_symlinks=follow)
                    if _should_ignore(path, previous)
                    and self._relative_path(str(repo_root / path)) is not None
                }
            # Purge by stored path only: no repository inventory, stats or reads.
            ignored_files = []
            for stored_path in store.get_all_files():
                try:
                    stored_relative = PurePosixPath(normalize_file_path(stored_path)).relative_to(
                        PurePosixPath(normalize_file_path(repo_root))
                    )
                except ValueError:
                    continue
                if _should_ignore(stored_relative.as_posix(), ignore_patterns):
                    ignored_files.append(stored_path)
            removed = (
                store.remove_files_permanently(ignored_files, stored_paths=True)
                if ignored_files else 0
            )
            return removed, newly_included

        def _stored_descendants(self, relative_directory: str) -> set[str]:
            # Stored file paths use POSIX separators (#774).
            directory = normalize_file_path(repo_root / relative_directory) + "/"
            return {
                str(Path(file_path).relative_to(repo_root))
                for file_path in store.get_all_files()
                if file_path.startswith(directory)
            }

        def _parseable_file(self, relative_path: str) -> bool:
            absolute_path = repo_root / relative_path
            resolved_path = absolute_path.resolve()
            try:
                resolved_path.relative_to(resolved_root)
            except ValueError:
                return False
            return (
                absolute_path.is_file()
                and not absolute_path.is_symlink()
                and parser.detect_language(absolute_path) is not None
                and not _is_binary(absolute_path)
            )

        def _parseable_descendants(self, relative_directory: str) -> set[str]:
            directory = repo_root / relative_directory
            if not directory.is_dir() or directory.is_symlink():
                return set()
            return {
                str(path.relative_to(repo_root))
                for path in directory.rglob("*")
                if self._parseable_file(str(path.relative_to(repo_root)))
                and not _should_ignore(str(path.relative_to(repo_root)), ignore_patterns)
            }

        def _event_paths(self, event: FileSystemEvent) -> set[str]:
            paths: set[str] = set()
            source = self._relative_path(os.fsdecode(event.src_path))
            destination_path = getattr(event, "dest_path", "")
            destination = (
                self._relative_path(os.fsdecode(destination_path))
                if destination_path
                else None
            )
            if event.is_directory:
                if source is not None and event.event_type in {"deleted", "moved"}:
                    paths.update(self._stored_descendants(source))
                if destination is not None:
                    paths.update(self._parseable_descendants(destination))
                elif source is not None and event.event_type == "created":
                    paths.update(self._parseable_descendants(source))
            else:
                if source is not None and event.event_type in {"deleted", "moved"}:
                    paths.add(source)
                elif source is not None and (
                    self._parseable_file(source) or _is_csharp_project(source)
                    or js_config_scope.may_steer_imports(source)
                ):
                    paths.add(source)
                if destination is not None and (
                    self._parseable_file(destination) or _is_csharp_project(destination)
                    or js_config_scope.may_steer_imports(destination)
                ):
                    paths.add(destination)
            return paths

        def _remember_followed(self) -> None:
            tree = _followed_tree(repo_root, ignore_patterns)
            self.followed_links = set(tree.links)
            self.outside_roots = _outermost(tree.outside)
            self.inside_roots = _outermost(tree.inside)

        def _touches_followed(self, events: list[FileSystemEvent]) -> tuple[bool, bool]:
            """Whether a batch changes a symlinked folder, and whether it
            changes a file in a followed folder outside the repository or
            adds or removes one in a followed folder inside it."""
            links_changed = False
            contents_changed = False
            for event in events:
                for raw in (event.src_path, getattr(event, "dest_path", "")):
                    if not raw:
                        continue
                    candidate = Path(os.path.abspath(os.fsdecode(raw)))
                    try:
                        relative = candidate.relative_to(lexical_root).as_posix()
                    except ValueError:
                        spelled = normalize_file_path(candidate)
                        if any(
                            spelled == root or spelled.startswith(root.rstrip("/") + "/")
                            for root in self.outside_roots
                        ):
                            contents_changed = True
                            if os.path.islink(candidate):
                                links_changed = True
                        continue
                    if relative == "." or _should_ignore(relative, ignore_patterns):
                        continue
                    if os.path.islink(candidate):
                        links_changed = True
                        continue
                    if event.event_type in {"created", "deleted", "moved"} and any(
                        relative == root or relative.startswith(root + "/")
                        for root in self.inside_roots
                    ):
                        # The file is in the graph only through the link, so
                        # the record must hold it for it to go with the link.
                        contents_changed = True
                    prefix = relative + "/"
                    if any(
                        link == relative or link.startswith(prefix)
                        for link in self.followed_links
                    ) or (
                        event.is_directory
                        and _holds_symlink(candidate, relative, ignore_patterns)
                    ):
                        links_changed = True
            return links_changed, contents_changed

        def _reconcile_followed(self) -> int:
            # The files behind a link raise no events under the link's path,
            # so compare what the links reach now with the graph, the way an
            # update does: new files are added, gone ones dropped, and only
            # the followed files are read again. A link inside a followed
            # folder may have changed too, so the set of links is re-read.
            result = incremental_update(
                repo_root, store, changed_files=[], reconcile_stale=False,
                follow_symlinks=True, reconcile_followed=True,
            )
            _raise_watch_update_errors(result, "symlinked folder reconciliation")
            self._remember_followed()
            return int(result["files_updated"])

        def _skipped_paths(self, events: list[FileSystemEvent]) -> list[str] | None:
            """The files a batch that waits names, or None to ask for a rescan.

            Kept to what is cheap and certain: a folder event, a change to
            the ignore rules or a project file, or a path through a followed
            link asks for a rescan rather than an answer worked out here.
            """
            paths: set[str] = set()
            for event in events:
                if event.is_directory:
                    return None
                for raw in (event.src_path, getattr(event, "dest_path", "")):
                    if not raw:
                        continue
                    relative = self._relative_path(os.fsdecode(raw), apply_ignores=False)
                    if relative is None:
                        if follow:
                            return None
                        continue
                    if changes_file_rules(relative):
                        return None
                    if _should_ignore(relative, ignore_patterns):
                        continue
                    paths.add(Path(relative).as_posix())
            return sorted(paths)

        def _note_skipped(self, events: list[FileSystemEvent]) -> None:
            """Leave a pending-update note for a batch that has to wait.

            The batch is retried anyway, so the note is for the writer that
            holds the lock (it can add the change before it lets go) and for
            a watcher that dies before its retry.
            """
            files = self._skipped_paths(events)
            if files == []:
                return
            if not self.notes or not self.notes[-1].exists():
                # The holder has read them, or none were left yet.
                self.notes, self.noted = [], set()
            elif self.noted is None or (files is not None and set(files) <= self.noted):
                return
            note = record_pending_update(store.db_path, files)
            if note is None:
                return
            self.notes.append(note)
            if files is None or self.noted is None:
                self.noted = None
            else:
                self.noted |= set(files)

        def run_pending_pass(self, batch: PendingBatch) -> bool:
            """One extra pass for the notes that runs which stood down left.

            Files that fail to parse are logged rather than raised: the pass
            is for someone else's edit, and a note that failed the watcher
            would fail it again on every restart. A named file the graph does
            not hold yet asks for a rescan (see :func:`graph_holds_files`).
            Returns False, so the notes stay, when Git cannot say whether
            such a file belongs in the graph.
            """
            named: list[str] | None = None
            if batch.rescan or not graph_holds_files(repo_root, store, batch.files):
                # What the run that stood down would have done: Git's changes
                # since the graph's commit, every stored file's hash, and
                # stale files.
                result = None
                base = resolve_incremental_base(repo_root, store)
                if base is not None:
                    try:
                        result = incremental_update(
                            repo_root, store, base=base, follow_symlinks=follow,
                        )
                    except ChangeDiscoveryError as exc:
                        logger.warning(
                            "Pending update pass for %s could not ask Git what "
                            "changed: %s", repo_root, exc,
                        )
                if result is None and not batch.rescan:
                    # The hash pass below never adds a file, so the new file
                    # the note names would be lost. Read the named files Git
                    # would take instead.
                    named = files_git_would_take(repo_root, store, batch.files)
                    if named is None:
                        return False
                elif result is None:
                    # The hashes and stale files can still be checked, as at
                    # start-up.
                    result = incremental_update(
                        repo_root, store, changed_files=[], follow_symlinks=follow,
                    )
            else:
                named = list(batch.files)
            if named is not None:
                result = incremental_update(
                    repo_root, store, changed_files=named,
                    reconcile_stale=False, follow_symlinks=follow, keep_anchor=True,
                )
            if result.get("errors"):
                logger.warning(
                    "Pending update pass for %s could not parse: %s", repo_root,
                    ", ".join(str(e.get("file", "?")) for e in result["errors"][:5]),
                )
            if on_files_updated is not None and result.get("files_updated", 0) > 0:
                _raise_watch_postprocess_warnings(on_files_updated(store))
            return True

        def process(self, events: list[FileSystemEvent]) -> None:
            with self.lock:
                try:
                    acquired = self.write_lock.acquire()
                except DataFolderError as exc:
                    # The data folder was replaced, say by a link a checkout
                    # brought. The watcher stops rather than write there.
                    self.failure = exc
                    return
                if not acquired:
                    # Another process is writing this graph. Never wait for it
                    # here: the debouncer calls this with its condition held,
                    # so waiting would stop the watcher from shutting down.
                    logger.debug(
                        "Watch batch for %s waits on the write lock (PID %s)",
                        repo_root, self.write_lock.holder_pid(),
                    )
                    try:
                        self._note_skipped(events)
                    except OSError as exc:
                        logger.warning("Cannot note a waiting watch batch: %s", exc)
                    debouncer.requeue(events)
                    return
                drain = PendingDrain(store.db_path, repo_root)
                # Recorded before the work so a stalled watcher is distinguishable
                # from a watcher whose repository is simply quiet.
                self.last_event_at = time.time()
                self.events_seen += len(events)
                try:
                    patterns_before = ignore_patterns
                    files_updated, newly_included = self._refresh_ignore_patterns(events)
                    changed_files = sorted(
                        newly_included
                        | {path for event in events for path in self._event_paths(event)}
                    )
                    if changed_files:
                        result = incremental_update(
                            repo_root,
                            store,
                            changed_files=changed_files,
                            reconcile_stale=False,
                            follow_symlinks=follow,
                        )
                        _raise_watch_update_errors(result, "incremental update")
                        files_updated += result["files_updated"]
                    if follow:
                        links_changed, contents_changed = self._touches_followed(events)
                        links_changed = links_changed or ignore_patterns is not patterns_before
                        if links_changed or contents_changed:
                            files_updated += self._reconcile_followed()
                    if on_files_updated is not None and (
                        files_updated > 0
                        # A project file change parses nothing but can rebind
                        # C# calls in unchanged files; the binder marks flows.
                        or (changed_files and store.get_metadata("csharp_flows_dirty") == "1")
                    ):
                        postprocess_result = on_files_updated(store)
                        _raise_watch_postprocess_warnings(postprocess_result)
                    # This batch was what this watcher's own notes asked for.
                    drain.covered(self.notes)
                    self.notes, self.noted = [], set()
                    # Runs that stood down while this batch wrote, hooks
                    # included, are added before the lock goes.
                    drain.run(self.run_pending_pass)
                except BaseException as exc:
                    self.failure = exc
                finally:
                    self.write_lock.release()
                if self.failure is None:
                    try:
                        drain.after_release(self.write_lock, self.run_pending_pass)
                    except BaseException as exc:
                        self.failure = exc

        def raise_if_failed(self) -> None:
            if isinstance(self.failure, DataFolderError):
                raise self.failure  # its own message says what to do
            if self.failure is not None:
                raise RuntimeError("watch update failed") from self.failure

    processor = WatchBatchProcessor()
    debouncer = _WatchDebouncer(_DEBOUNCE_SECONDS, processor.process)
    write_lock_file = write_lock_path(store.db_path)
    notes_dir = store.db_path.parent

    class GraphUpdateHandler(FileSystemEventHandler):
        def dispatch(self, event: FileSystemEvent) -> None:
            if event.event_type not in {"created", "modified", "deleted", "moved"}:
                return
            if event.is_directory and event.event_type == "modified":
                return
            if _event_only_touches(event, write_lock_file):
                # Every batch rewrites the lock file when it takes the lock. A
                # watch on the whole repository sees that, and acting on it
                # would take the lock again, once a debounce, for ever.
                return
            if _event_only_touches_notes(event, notes_dir):
                # Pending-update notes come and go with every skipped run. A
                # data directory inside the repository must not turn them into
                # batches of their own.
                return
            if (
                event.is_directory
                and on_directory_changed is not None
                and _inside_lexical_root(event.src_path)
            ):
                # A followed folder outside the repository is not part of
                # the repository's watch plan.
                on_directory_changed()
            debouncer.handle_event(event)

        def start(self) -> None:
            debouncer.start()

        def stop(self) -> None:
            debouncer.stop()
            debouncer.join()

        def process(self, events: list[FileSystemEvent]) -> None:
            processor.process(events)

        def serialized(self) -> threading.Lock:
            """The lock event batches hold while they write to the graph."""
            return processor.lock

        def raise_if_failed(self) -> None:
            processor.raise_if_failed()

        def run_pending_pass(self, batch: PendingBatch) -> bool:
            """One extra pass for pending-update notes, as a batch runs it."""
            return processor.run_pending_pass(batch)

        @property
        def ignore_patterns(self) -> list[str]:
            # Lists are replaced, never mutated, by the batch processor. The
            # supervisor can therefore adopt one consistent snapshot per tick.
            return ignore_patterns

        @property
        def last_event_at(self) -> float | None:
            return processor.last_event_at

        @property
        def events_seen(self) -> int:
            return processor.events_seen

        @property
        def outside_roots(self) -> set[str]:
            """Followed folders outside the repository, to watch as well."""
            return processor.outside_roots

    def _inside_lexical_root(raw: Any) -> bool:
        try:
            Path(os.path.abspath(os.fsdecode(raw))).relative_to(lexical_root)
        except (TypeError, ValueError):
            return False
        return True

    return GraphUpdateHandler()


def _sync_watch_tree(supervisor: _WatchSupervisor, handler: Any) -> None:
    """Reconcile watches, then bring the graph in line with what changed.

    A directory adopted this tick may already hold files, and one that
    vanished may still have nodes in the graph — on macOS neither produces a
    single event, so the sync has to do the bookkeeping itself.  The work goes
    through the debouncer, exactly as a real event would, so indexing a large
    new directory never blocks the loop that publishes the heartbeat.
    """
    from watchdog.events import DirCreatedEvent, DirDeletedEvent

    adopted, vanished = supervisor.sync_watches(ignore_patterns=handler.ignore_patterns)
    outside_roots = getattr(handler, "outside_roots", None)
    if isinstance(outside_roots, (set, frozenset)):
        supervisor.sync_extra_roots(set(outside_roots))
    for path in [*adopted, *supervisor.take_refused_to_index()]:
        handler.dispatch(DirCreatedEvent(path))
    for path in vanished:
        handler.dispatch(DirDeletedEvent(path))


def _wait_for_watch_write_lock(
    lock: WriteLock,
    supervisor: _WatchSupervisor,
    stop_event: threading.Event | None,
) -> bool:
    """Take the write lock for startup, waiting out whoever holds it.

    A watcher started during a build has work to do once the build ends, so it
    waits rather than stands down, and the daemon does not see it die. It polls:
    a blocking lock could not notice *stop_event* and would hold up an MCP
    server's shutdown, and the heartbeat has to keep going or a healthy watcher
    reads as stalled. Returns False if told to stop first.
    """
    while not lock.acquire():
        supervisor.report_health(observer_alive=True, phase="initial-build")
        if stop_event is None:
            time.sleep(_WATCH_LOCK_POLL_SECONDS)
        elif stop_event.wait(_WATCH_LOCK_POLL_SECONDS):
            return False
    return True


def _install_sigterm_interrupt() -> Callable[[], None]:
    """Make SIGTERM unwind like Ctrl+C, and return an undo callable.

    ``crg-daemon stop`` terminates its children, so without this the watcher
    dies at 143 and leaves its health file behind, which then reads as a
    stalled watcher forever.  Only the main thread may install handlers.
    """
    def _raise_interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    try:
        previous = signal.signal(signal.SIGTERM, _raise_interrupt)
    except (ValueError, OSError, AttributeError):  # not the main thread, or no SIGTERM
        return lambda: None

    def _restore() -> None:
        try:
            signal.signal(signal.SIGTERM, previous)
        except (ValueError, OSError):  # pragma: no cover - shutdown race
            pass

    return _restore


def watch(
    repo_root: Path,
    store: GraphStore,
    on_files_updated: Optional[Callable] = None,
    stop_event: threading.Event | None = None,
    follow_symlinks: bool | None = None,
) -> None:
    """Watch for file changes and auto-update the graph.

    Uses a one-second debounce to batch rapid-fire saves into a single update.

    Ignored trees are never handed to the OS watcher, and every tick checks
    that watchdog's own threads are still running: a dead one raises, so the
    process exits non-zero and the daemon restarts it instead of the graph
    going quietly stale.  See: #811.

    Args:
        repo_root: Repository root to watch.
        store: Graph database to update.
        on_files_updated: Optional callback invoked after each debounced
            batch of file updates completes.  Receives the store as its
            only argument.  Used by the CLI and MCP auto-watch to run post-processing
            (FTS, flows, communities) after watch updates.
        stop_event: Optional event that ends the loop cleanly, for callers
            that run ``watch`` on a thread they need to shut down.
        follow_symlinks: Follow symlinked folders inside the repository, as
            :func:`full_build` does. When *None*, falls back to the
            ``CRG_FOLLOW_SYMLINKS`` env var. Default: off.

    Raises:
        RuntimeError: if a watch update fails, or if the filesystem observer
            stops running.
    """
    from watchdog.events import DirCreatedEvent, DirDeletedEvent

    # One boundary, once: ``--repo .`` reaches here relative, and every path
    # comparison below — stored file paths, watch keys, event paths — assumes
    # they are all spelled the same way.
    repo_root = _canonical_repo_root(repo_root)
    # Refuse a graph built for another root before anything can queue a write
    # to it.  Startup reconciliation checks this too, but only once the
    # observer below is running: a batch captured meanwhile waits on the
    # processing lock, and batches skip the check (reconcile_stale=False), so
    # it would write to the refused graph as soon as startup let go.
    _assert_graph_matches_root(repo_root, store)
    supervisor = _WatchSupervisor(
        None,
        repo_root,
        _load_ignore_patterns(repo_root),
        health_path=_watch_health_path(repo_root),
    )
    # The first build of a large repository takes minutes.  Without a
    # heartbeat up front, ``crg-daemon status`` calls that healthy watcher
    # stalled for the whole build.
    supervisor.report_health(observer_alive=True, phase="initial-build", force=True)

    observer = make_observer()
    supervisor.attach(observer)
    handler = _create_watch_handler(
        repo_root, store, on_files_updated, supervisor.request_replan,
        follow_symlinks=follow_symlinks,
    )
    supervisor.schedule_initial(handler)
    outside_roots = getattr(handler, "outside_roots", None)
    if isinstance(outside_roots, (set, frozenset)) and outside_roots:
        supervisor.sync_extra_roots(set(outside_roots))
    handler.start()
    observer_started = False
    try:
        # The observer starts before reconciliation reads anything, so a file
        # saved during startup — post-processing a large graph takes seconds —
        # is either read by reconciliation or captured as an event.  The batch
        # lock is taken first: captured events wait in the debouncer and are
        # written to the graph only after startup, never alongside it.  Nothing
        # here may dispatch to the handler while holding the lock: the
        # debouncer holds its own lock while it waits for this one.
        with handler.serialized():
            observer.start()
            observer_started = True
            write_lock = WriteLock(store.db_path)
            if _wait_for_watch_write_lock(write_lock, supervisor, stop_event):
                drain = PendingDrain(store.db_path, repo_root)
                try:
                    initial = incremental_update(
                        repo_root, store, changed_files=[], follow_symlinks=follow_symlinks,
                    )
                    _raise_watch_update_errors(initial, "initial watch reconciliation")
                    if initial["files_updated"] > 0 and on_files_updated is not None:
                        postprocess_result = on_files_updated(store)
                        _raise_watch_postprocess_warnings(postprocess_result)
                    # Notes left by runs that stood down, including any a
                    # killed process left behind.
                    drain.run(handler.run_pending_pass)
                finally:
                    write_lock.release()
                drain.after_release(write_lock, handler.run_pending_pass)
    except BaseException:
        # Outside the lock, so a batch already waiting can finish; stopping the
        # debouncer joins it, and no writer outlives this call.
        _run_time_boxed(observer.stop, "observer stop")
        if observer_started:
            observer.join(timeout=_WATCH_STOP_TIMEOUT)
        handler.stop()
        raise
    supervisor.report_health(observer_alive=True, force=True)

    logger.info("Watching %s for changes... (Ctrl+C to stop)", repo_root)
    restore_sigterm = _install_sigterm_interrupt()
    try:
        import time as _time

        while True:
            if stop_event is not None:
                if stop_event.wait(_WATCH_TICK_SECONDS):
                    break
            else:
                _time.sleep(_WATCH_TICK_SECONDS)
            handler.raise_if_failed()
            _sync_watch_tree(supervisor, handler)
            if not supervisor.watched_paths:
                # Nothing is being watched at all: every schedule was refused,
                # or every watched directory went away. Either way the process
                # would otherwise sit here forever reporting perfect health
                # while the graph silently froze. Try to recover once, then
                # exit loudly so the daemon restarts it.
                if not supervisor.rewatch_all():
                    supervisor.report_health(
                        observer_alive=False,
                        last_event_at=handler.last_event_at,
                        events_seen=handler.events_seen,
                        dead_threads=("no filesystem watches",),
                        force=True,
                    )
                    logger.error(
                        "No filesystem watches could be established on %s (the OS "
                        "watch limit is the usual cause); this watcher is exiting "
                        "rather than reporting health while watching nothing. "
                        "Raise the limit (Linux: fs.inotify.max_user_watches) or "
                        "CRG_MAX_WATCH_SCHEDULES, then restart it.",
                        repo_root,
                    )
                    raise RuntimeError(
                        f"watch observer has no watches on {repo_root}: the OS "
                        "refused every watch (watch limit exhausted)"
                    )
            dead, repaired = supervisor.check_liveness()
            for path in repaired:
                # A rescheduled watch missed whatever happened while it was
                # down, so re-read the directory rather than trust the gap.
                # Both halves are needed: the deletion contributes the stored
                # descendants, without which a file removed during the outage
                # keeps its rows, and the creation contributes what is on disk
                # now.  Watch batches run with reconcile_stale=False, so
                # nothing else would ever catch the stale side.
                handler.dispatch(DirDeletedEvent(path))
                handler.dispatch(DirCreatedEvent(path))
            if dead:
                names = ", ".join(dead)
                supervisor.report_health(
                    observer_alive=False,
                    last_event_at=handler.last_event_at,
                    events_seen=handler.events_seen,
                    dead_threads=tuple(dead),
                    force=True,
                )
                logger.error(
                    "Filesystem watcher thread(s) died (%s); %s would stop updating "
                    "silently, so this watcher is exiting for the daemon to restart it",
                    names,
                    repo_root,
                )
                raise RuntimeError(f"watch observer stopped: dead thread(s) {names}")
            supervisor.report_health(
                observer_alive=True,
                last_event_at=handler.last_event_at,
                events_seen=handler.events_seen,
            )
        supervisor.clear_health()
    except KeyboardInterrupt:
        supervisor.clear_health()
        _run_time_boxed(observer.stop, "observer stop")
    finally:
        restore_sigterm()
        _run_time_boxed(observer.stop, "observer stop")
        observer.join(timeout=_WATCH_STOP_TIMEOUT)
        handler.stop()
    logger.info("Watch stopped.")


def start_watch_thread(
    repo_root: Path,
    store: GraphStore,
    daemon: bool = True,
    *,
    on_files_updated: Optional[Callable] = None,
    stop_event: threading.Event | None = None,
) -> threading.Thread | None:
    """Start watch mode in a background thread.

    ``on_files_updated`` is forwarded to ``watch`` for post-processing
    after changed batches, including startup reconciliation.

    Returns the started thread, or None if watchdog is unavailable. Set
    *stop_event* and join the returned thread before closing its store.
    """
    try:
        import watchdog  # noqa: F401
    except ImportError:
        logger.warning("watchdog not installed; auto-watch disabled")
        return None

    def _run() -> None:
        # A thread cannot take the process down, so the one thing it must not
        # do is die quietly: the server would keep serving a frozen graph.
        try:
            if stop_event is None:
                watch(repo_root, store, on_files_updated=on_files_updated)
            else:
                watch(
                    repo_root, store,
                    on_files_updated=on_files_updated, stop_event=stop_event,
                )
        except (RuntimeError, DataFolderError) as exc:
            logger.error("Auto-watch for %s stopped: %s", repo_root, exc)

    thread = threading.Thread(
        target=_run,
        daemon=daemon,
        name="crg-watch",
    )
    thread.start()
    logger.info("Auto-watch started for %s", repo_root)
    return thread
