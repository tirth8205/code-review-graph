"""Shared constants for code-review-graph."""

from __future__ import annotations

import base64
import logging
import math
import os
from pathlib import Path, PurePath
from typing import Any

logger = logging.getLogger(__name__)

READ_ONLY_ENV = "CRG_READ_ONLY"


def read_only_requested() -> bool:
    """Return whether this process must avoid writes to graph state."""
    return os.environ.get(READ_ONLY_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def server_icons() -> list[Any]:
    """The logo an MCP client may show for this server.

    The image is inside the reply, so showing it never contacts a website.
    """
    from mcp.types import Icon

    try:
        image = (Path(__file__).parent / "assets" / "logo.png").read_bytes()
    except OSError as exc:
        logger.warning("Could not read the logo: %s", exc)
        return []
    source = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
    # The field is mimeType in mcp 1.x and mime_type in 2.x. Both read this spelling.
    return [Icon.model_validate({"src": source, "mimeType": "image/png", "sizes": ["128x128"]})]


# ---------------------------------------------------------------------------
# Numeric environment overrides (#912)
# ---------------------------------------------------------------------------
#
# Most of these are read at module scope, so a typo in a shell profile used to
# abort the import with a bare ``ValueError: invalid literal for int()`` — a
# traceback that never named the variable at fault and killed every command,
# including the ones that do not use the setting. One helper, used by every
# numeric override in the package, keeps that impossible: an unusable value
# falls back to the documented default and says so once, by name.

_warned_env_vars: set[str] = set()


def _warn_invalid_env(name: str, raw: str, default: object) -> None:
    """Warn once per variable that its value was ignored."""
    if name in _warned_env_vars:
        return
    _warned_env_vars.add(name)
    logger.warning(
        "Ignoring invalid %s=%r (not a number); using the default %s.",
        name,
        raw,
        default,
    )


def env_int(name: str, default: int) -> int:
    """Read *name* as an int, falling back to *default* when it is unusable.

    An unset variable is the default silently; a set-but-unparseable one
    (empty string, word, version number) is the default *and* a warning
    naming the variable, so the operator can find the typo.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw.strip())
    except (TypeError, ValueError):
        _warn_invalid_env(name, raw, default)
        return default


def env_float(name: str, default: float) -> float:
    """Read *name* as a float. See :func:`env_int` for the fallback rules.

    NaN and infinity are rejected alongside unparseable text: they are
    accepted by ``float()`` but poison every comparison they reach.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        _warn_invalid_env(name, raw, default)
        return default
    if not math.isfinite(value):
        _warn_invalid_env(name, raw, default)
        return default
    return value


def _bounded_float_env(
    name: str,
    default: float,
    *,
    lower: float,
    upper: float,
) -> float:
    """Read a finite float strictly inside ``(lower, upper)``.

    Invalid environment configuration falls back to the documented default
    instead of making graph traversal unbounded or failing during import.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or not lower < value < upper:
        return default
    return value

SECURITY_KEYWORDS: frozenset[str] = frozenset({
    "auth", "login", "password", "token", "session", "crypt", "secret",
    "credential", "permission", "sql", "query", "execute", "connect",
    "socket", "request", "http", "sanitize", "validate", "encrypt",
    "decrypt", "hash", "sign", "verify", "admin", "privilege",
})

# ---------------------------------------------------------------------------
# Version-control subprocess budgets
# ---------------------------------------------------------------------------

#: Seconds allowed for one Git or SVN subprocess. Build, incremental update and
#: watch all inherit it, and they legitimately run long commands, so the
#: default stays generous.
#:
#: Read once, at import: the value has to be stable for the life of a process
#: so a long build cannot have the budget change underneath it. A test that
#: sets ``CRG_GIT_TIMEOUT`` after import will not see it; set it in the child
#: process's environment instead.
#:
#: Previously defined twice, byte-identically, at ``changes.py:35`` and
#: ``incremental.py:731``. Two definitions of one budget is one too many —
#: they cannot be told apart at a call site and they drift. Both modules now
#: alias this one.
GIT_TIMEOUT = env_int("CRG_GIT_TIMEOUT", 30)  # seconds

#: Seconds allowed for one subprocess in the change-discovery chain when
#: neither ``CRG_DISCOVERY_TIMEOUT`` nor ``CRG_GIT_TIMEOUT`` is set.
DISCOVERY_TIMEOUT_DEFAULT = 5.0

#: Name of the variable that sets :func:`discovery_timeout` directly.
DISCOVERY_TIMEOUT_ENV = "CRG_DISCOVERY_TIMEOUT"

#: Name of the general Git budget's variable. Read here as a *string* to tell
#: "the operator set this" from "it defaulted to 30", which :data:`GIT_TIMEOUT`
#: alone cannot express.
GIT_TIMEOUT_ENV = "CRG_GIT_TIMEOUT"


def discovery_timeout() -> float:
    """Return the per-subprocess budget for read-only change discovery.

    Discovery is what a review tool runs when the caller did **not** pass
    ``changed_files``: ``resolve_review_base`` -> ``get_changed_files`` ->
    ``get_staged_and_unstaged``, three or four Git subprocesses in series. At
    the 30-second :data:`GIT_TIMEOUT` default that chain has a two-minute
    worst case, which is how one MCP review call overruns a client's request
    ceiling and comes back as MCP error -32001 (#262). All discovery is ever
    answering is "what am I looking at?", so it gets its own, far shorter
    budget by default, and build/update/watch keep the generous one.

    A short budget is only safe because discovery runs with ``require_vcs``:
    exhausting it raises
    :class:`~code_review_graph.errors.ChangeDiscoveryError` rather than
    returning an empty list. Shortening a budget that failed *silently* would
    only make a wrong all-clear more likely; shortening one that fails *loudly*
    trades a client-side -32001 for a message naming the knob.

    Resolved on **every call**, deliberately. ``CRG_GIT_TIMEOUT`` is parsed
    once at import into :data:`GIT_TIMEOUT`, so a test or a long-lived MCP
    server that sets that variable afterwards never sees the new value.
    Whatever these variables say when a discovery call starts is what that
    call uses.

    Precedence:

    1. ``CRG_DISCOVERY_TIMEOUT``, when it parses as a number >= 0. Used as
       given, including values above :data:`GIT_TIMEOUT` -- an explicit
       override is an instruction, not a hint.
    2. Otherwise ``CRG_GIT_TIMEOUT`` when the operator set it, verbatim.
       Raising that variable is the documented answer to slow Git, and it
       predates this one; a new default must not quietly cap it. Someone who
       asked for 120 seconds of Git gets 120 seconds of discovery.
    3. Otherwise :data:`DISCOVERY_TIMEOUT_DEFAULT`, capped at
       :data:`GIT_TIMEOUT` so an unset-but-lowered general budget still wins.

    An unparseable or negative value logs a warning and falls back to the next
    rule rather than leaving discovery unbounded or raising inside a tool call.
    """
    explicit_git = os.environ.get(GIT_TIMEOUT_ENV)
    if explicit_git is not None and explicit_git.strip():
        fallback = float(GIT_TIMEOUT)
    else:
        fallback = min(DISCOVERY_TIMEOUT_DEFAULT, float(GIT_TIMEOUT))

    raw = os.environ.get(DISCOVERY_TIMEOUT_ENV)
    if raw is None or not raw.strip():
        return fallback
    value = env_float(DISCOVERY_TIMEOUT_ENV, fallback)
    if value < 0:
        logger.warning(
            "Ignoring invalid %s=%r (negative); using %.3gs for change "
            "discovery.", DISCOVERY_TIMEOUT_ENV, raw, fallback,
        )
        return fallback
    return value


# ---------------------------------------------------------------------------
# Configurable limits (override via environment variables)
# ---------------------------------------------------------------------------
MAX_IMPACT_NODES = env_int("CRG_MAX_IMPACT_NODES", 500)
MAX_IMPACT_DEPTH = env_int("CRG_MAX_IMPACT_DEPTH", 2)
MAX_BFS_DEPTH = env_int("CRG_MAX_BFS_DEPTH", 15)
MAX_SEARCH_RESULTS = env_int("CRG_MAX_SEARCH_RESULTS", 20)

# How far up the CALLS graph a test-gap report looks for a tested caller
# before calling a changed symbol unreached. Measured on this repository's
# staging..testing delta rather than picked: hop 1 accounts for 6 of the 7
# recoverable symbols and hop 2 for the last one, while hops 3-5 recover
# nothing and each one re-labels roughly another 8% of all production symbols
# as "covered". Two hops is where the rule still discriminates. See #1047.
CALLER_TEST_ROUTE_DEPTH = env_int("CRG_CALLER_TEST_ROUTE_DEPTH", 2)

# A frontier node with more incoming CALLS than this is a hub, and is not
# expanded when walking up for a tested caller. Two reasons, both measured on
# this repository: "one of my 1,800 callers has a test" is no evidence about
# this symbol, and expanding a hub is what makes the walk expensive. The
# limit is per node, never a budget shared across the change set -- a shared
# budget lets one hub in a pull request erase the routes of every other
# symbol in it. 500 sits above this graph's 99.5th percentile of in-degree
# (374) and excludes 10 of 3,415 call targets. See #1047.
CALLER_TEST_ROUTE_MAX_CALLERS = env_int("CRG_CALLER_TEST_ROUTE_MAX_CALLERS", 500)

# Impact traversal engine: "sql" (bounded SQLite relaxation) or "networkx".
BFS_ENGINE = os.environ.get("CRG_BFS_ENGINE", "sql")

# ---------------------------------------------------------------------------
# Impact-radius scoring
# ---------------------------------------------------------------------------
# Each hop multiplies the best score so strongly coupled nodes rank first.
# These review-risk weights intentionally differ from community-clustering
# affinity weights.
IMPACT_EDGE_WEIGHTS: dict[str, float] = {
    "CALLS": 1.0,
    "INHERITS": 0.9,
    "OVERRIDES": 0.9,
    "IMPLEMENTS": 0.9,
    "TESTED_BY": 0.7,
    "REFERENCES": 0.6,
    "DEPENDS_ON": 0.6,
    "IMPORTS_FROM": 0.5,
    "CONTAINS": 0.3,
}
IMPACT_DEFAULT_EDGE_WEIGHT = 0.5

# Stored dependency edges point from the dependent to its dependency, so impact
# normally propagates against the stored edge (target -> source). TESTED_BY is
# intentionally stored in the opposite orientation (production -> test).
# CONTAINS is not traversed: changing a file already seeds every node in it, and
# following containment can bridge into unrelated structure through stale edges.
IMPACT_DIRECTION_INCOMING = "incoming"
IMPACT_DIRECTION_OUTGOING = "outgoing"
IMPACT_DIRECTION_NONE = "none"
IMPACT_EDGE_DIRECTIONS: dict[str, str] = {
    "CALLS": IMPACT_DIRECTION_INCOMING,
    "INHERITS": IMPACT_DIRECTION_INCOMING,
    "OVERRIDES": IMPACT_DIRECTION_INCOMING,
    "IMPLEMENTS": IMPACT_DIRECTION_INCOMING,
    "TESTED_BY": IMPACT_DIRECTION_OUTGOING,
    "REFERENCES": IMPACT_DIRECTION_INCOMING,
    "DEPENDS_ON": IMPACT_DIRECTION_INCOMING,
    "IMPORTS_FROM": IMPACT_DIRECTION_INCOMING,
    "CONTAINS": IMPACT_DIRECTION_NONE,
}
# Unknown relationships conservatively follow the dominant graph convention:
# source depends on target. This includes possible dependents without claiming
# that a changed node's own unclassified dependency is impacted.
IMPACT_DEFAULT_EDGE_DIRECTION = IMPACT_DIRECTION_INCOMING

IMPACT_DEPTH_DECAY = _bounded_float_env(
    "CRG_IMPACT_DEPTH_DECAY", 0.6, lower=0.0, upper=1.0,
)
IMPACT_SCORE_FLOOR = _bounded_float_env(
    "CRG_IMPACT_SCORE_FLOOR", 0.05, lower=0.0, upper=1.0,
)


#: Set to 1 by ``serve --multi-worktree`` for a child server whose ``--repo``
#: the router found from its working folder rather than from ``--repo`` or
#: ``CRG_REPO_ROOT``. That child then checks its root like any tool-call root.
SERVE_ROOT_NOT_NAMED_ENV = "CRG_SERVE_ROOT_NOT_NAMED"


#: Overrides the per-user state directory that holds ``registry.json``,
#: ``watch.toml``, ``daemon.pid``, ``daemon-state.json`` and ``logs/``.
#: Follows the same convention as CRG_DATA_DIR.
CRG_HOME_ENV = "CRG_HOME"


def home_folders() -> list[Path]:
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
        if home not in homes:
            homes.append(home)
    return homes


def crg_home() -> Path:
    """Return the per-user state directory for code-review-graph.

    ``$CRG_HOME`` wins when set and non-empty; otherwise
    ``~/.code-review-graph``.

    Resolved per call rather than captured in a module-level constant. An
    import-time constant cannot be redirected afterwards, which is what let
    the test suite write into the real home directory of whoever ran it: by
    the time a fixture set the variable, the value had already been frozen.
    """
    override = os.environ.get(CRG_HOME_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".code-review-graph"


# ---------------------------------------------------------------------------
# Starting this package's CLI with a Python interpreter
# ---------------------------------------------------------------------------
#
# ``python -m`` puts the folder it starts in first on ``sys.path``. Hooks, MCP
# servers and the daemon start in the repository being worked on, so a module
# file there (``code_review_graph/``, ``json.py``) would be imported in place
# of the installed one. ``-P`` leaves that folder out.

#: ``<python> -P -m code_review_graph``.
SAFE_PATH_CLI_ARGS: tuple[str, ...] = ("-P", "-m", "code_review_graph")

#: The one-line start-up 2.4.0.1 wrote for Python 3.10, which has no ``-P``. It
#: drops the empty entry ``-c`` puts first on ``sys.path``. Nothing writes it
#: now, but ``install``, ``uninstall`` and ``doctor`` still know it as ours.
PY310_CLI_BOOTSTRAP = (
    "import sys; sys.path[0] or sys.path.pop(0); "
    "from code_review_graph.cli import main; main()"
)

#: ``<python> -c <bootstrap>``, as 2.4.0.1 wrote it on Python 3.10.
PY310_CLI_ARGS: tuple[str, ...] = ("-c", PY310_CLI_BOOTSTRAP)


def python_cli_args() -> tuple[str, ...]:
    """Return the words after ``sys.executable`` that start this package's CLI.

    They do not put the working folder on ``sys.path``.
    """
    return SAFE_PATH_CLI_ARGS


# ---------------------------------------------------------------------------
# Directory-scoped import targets
# ---------------------------------------------------------------------------

#: ``edges.extra`` key that marks an ``IMPORTS_FROM`` target as a DIRECTORY
#: rather than a file. Two import forms name a directory: a Go import names a
#: package, and Ruby's ``require_all`` names a tree. Fanning either one out to
#: one edge per member file makes the edge count grow with imports times
#: package size -- 73,507 of kubernetes' import edges came from a single such
#: fan-out -- and makes an incremental update disagree with a rebuild, because
#: the edge's target set then depends on which files were in the package when
#: the importing file happened to be parsed. One edge names the directory and
#: the read path expands it; see ``expand_import_scope`` in graph.py.
IMPORT_SCOPE_KEY = "import_scope"

#: ``edges.extra`` key on a JS or TS ``IMPORTS_FROM`` edge written for a
#: re-export (``export { x } from "./x"``, ``export * from "./x"``). After an
#: ordinary edit an update re-parses such a barrel but not the files that
#: import it; after an import setting change it follows on to them.
IMPORT_REEXPORT_KEY = "reexport"

#: ``edges.extra`` key holding the qualified name an edge endpoint was written
#: with, once that name turned out to match no node. The endpoint itself goes
#: back to the plain name the source wrote. See
#: ``GraphStore._settle_unbound_endpoints``.
CLAIMED_ENDPOINT_KEY = "claimed_endpoint"

#: ``edges.extra`` key on an edge moved to the ancestor that declares the method
#: it calls. It holds the endpoint as the parser wrote it (``<file>::Leaf.run``),
#: so every later pass can check the move again from scratch. See
#: ``GraphStore._resolve_inherited_endpoints``.
INHERITED_ENDPOINT_KEY = "inherited_endpoint"

#: ``edges.extra`` key naming the class a call went through when the bare-name
#: resolver bound it to a method that class inherits.
INHERITED_THROUGH_KEY = "inherited_through"

#: ``edges.extra`` key on a plain Python call inside a function, such as
#: ``sorted(xs)``, that the parser kept away from a same-named method in its
#: file. Python never looks a bare name up in a class body from a function, so
#: no later pass may bind it to a method either. See: #1333
SKIPS_CLASS_SCOPE_KEY = "skips_class_scope"

#: Marks a plain Python call to a name that the calling function imports
#: itself, from modules whose files the parser could not find. It holds their
#: dotted names: only a symbol of one of them can be what the call reaches.
LOCAL_IMPORT_MODULES_KEY = "local_import_modules"

#: The target directory's own files are the imported unit; subdirectories are
#: separate packages and are NOT members. This is Go's rule.
IMPORT_SCOPE_PACKAGE = "package"

#: Every file below the target directory is a member, at any depth. This is
#: what the ``require_all`` gem loads.
IMPORT_SCOPE_TREE = "tree"

IMPORT_SCOPES = (IMPORT_SCOPE_PACKAGE, IMPORT_SCOPE_TREE)


# ---------------------------------------------------------------------------
# Path identity & memory reclamation helpers
# ---------------------------------------------------------------------------

def normalize_file_path(path: "str | os.PathLike[str]") -> str:
    """Return *path* as a forward-slash (POSIX) string for graph identity.

    ``file_path`` values and the path component of qualified names are graph
    identity: they must be separator-stable across operating systems so a
    graph built on Windows produces the same identifiers as one built on
    Linux/macOS, and so consumers that reconstruct identifiers from ``Path``
    objects always agree with the parser. See issue #774.

    Only apply this to file *paths* — never to symbol names: PHP namespace
    identifiers (``App\\Domain\\Job``) legitimately contain backslashes.
    """
    if isinstance(path, str):
        return path.replace("\\", "/") if "\\" in path else path
    if isinstance(path, PurePath):
        return path.as_posix()
    return str(path).replace("\\", "/")


_MALLOC_TRIM_FN: object | None = None
_MALLOC_TRIM_PROBED = False


def release_os_memory() -> None:
    """Run garbage collection and return free heap pages to the OS where supported.

    Python's pymalloc and glibc's ptmalloc retain freed arenas in the process
    address space after large graph builds, AST parses, or NetworkX/embedding
    operations. Calling ``malloc_trim(0)`` on Linux returns unused heap pages
    to the kernel, directly lowering resident memory (RSS).
    """
    global _MALLOC_TRIM_FN, _MALLOC_TRIM_PROBED
    import gc
    import sys

    gc.collect()
    if sys.platform.startswith("linux"):
        if not _MALLOC_TRIM_PROBED:
            _MALLOC_TRIM_PROBED = True
            try:
                import ctypes

                _MALLOC_TRIM_FN = ctypes.CDLL("libc.so.6").malloc_trim
            except Exception:
                _MALLOC_TRIM_FN = None
        if callable(_MALLOC_TRIM_FN):
            try:
                _MALLOC_TRIM_FN(0)
            except Exception as exc:
                logger.debug("malloc_trim(0) failed: %s", exc)


#: ``edges.extra`` key on an ``IMPORTS_FROM`` edge whose import does not run as
#: the importing file loads. No key means it does. Graphs built before this key
#: existed have none, so they read every import as a load-time one until rebuilt.
IMPORT_CONTEXT_KEY = "import_context"

#: Never runs: ``if TYPE_CHECKING:`` in Python, ``import type`` in TypeScript.
IMPORT_CONTEXT_TYPE_ONLY = "type_only"

#: Runs late: inside a function, a JavaScript dynamic ``import()``, a Ruby ``autoload``.
IMPORT_CONTEXT_DEFERRED = "deferred"

#: Python ``from . import sibling``: the edge to the package is only the route to
#: the sibling, and a file's own package is already loaded before the file is.
IMPORT_CONTEXT_PARENT_PACKAGE = "parent_package"

#: Most symbols one impact call may start from (``targets``). Each costs a few
#: indexed lookups, and a longer list is a diff, which ``changed_files`` takes.
MAX_IMPACT_TARGETS = 50

#: Most hops ``callers_of`` and ``callees_of`` walk when given ``depth``. Each
#: hop can multiply the answer; a larger depth is cut to this and said so.
MAX_CALL_DEPTH = 5

#: The ``query_graph`` patterns that take ``depth``.
DEPTH_PATTERNS = ("callers_of", "callees_of")

#: Every ``query_graph`` pattern and what it finds. The MCP tool and the CLI
#: ``query`` command both take these, so a new one reaches both.
QUERY_PATTERNS = {
    "callers_of": "Find all functions that call a given function",
    "references_to": "Find all nodes that reference a given symbol",
    "callees_of": "Find all functions called by a given function",
    "imports_of": "Find all imports of a given file or module",
    "importers_of": "Find all files that import a given file or module",
    "children_of": "Find all nodes contained in a file or class",
    "tests_for": "Find all tests for a given function or class",
    "inheritors_of": "Find all classes that inherit from a given class",
    "triggers_of": "Find methods invoked by a scheduler or other trigger",
    "triggered_by": "Find schedulers or other triggers that invoke a method",
    "publishers_of": "Find methods that publish an event",
    "listeners_of": "Find methods that listen for an event",
    "advises": "Find methods an AOP advice targets via its pointcut",
    "advised_by": "Find AOP advice methods that intercept a given method",
    "handlers_of": "Find methods that handle an endpoint",
    "endpoints_for": "Find endpoints handled by a method",
    "consumers_of": "Find classes that consume a Spring configuration property",
    "file_summary": "Get a summary of all nodes in a file",
    "path_to": "Find how a given symbol or file reaches another",
}

# ``extra`` key of a File node: a hash of what parsing the files that import it
# can depend on. See ``CodeParser._interface_fingerprint``.
INTERFACE_KEY = "interface"
