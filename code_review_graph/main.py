"""MCP server entry point for Code Review Graph.

Run as: code-review-graph serve
Communicates via stdio (standard MCP transport), or use
``code-review-graph serve --http`` for Streamable HTTP on localhost (port 5555
by default). The HTTP transport validates ``Host`` and ``Origin`` so the
endpoint cannot be driven cross-origin (e.g. via DNS rebinding); see
``code_review_graph.http_origin_guard``. Binding an address that is not
localhost needs ``--allow-remote``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

import anyio.to_thread
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.prompts import Message

from . import __version__
from . import incremental as _incremental
from .build_summary import shape_build_summary
from .constants import MAX_IMPACT_NODES, SERVE_ROOT_NOT_NAMED_ENV, env_int, server_icons
from .errors import DataFolderError

# The graph store and incremental module load with the server anyway (the
# watch thread needs both), so only the tool and prompt modules are deferred.
from .graph import GraphStore, _sanitize_name
from .incremental import find_project_root, get_db_path, start_watch_thread
from .registry import Registry

if TYPE_CHECKING:
    from .tools import (
        apply_refactor_func,
        build_or_update_graph,
        cross_repo_search_func,
        detect_changes_func,
        embed_graph,
        find_large_functions,
        generate_wiki_func,
        get_affected_flows_func,
        get_architecture_overview_func,
        get_bridge_nodes_func,
        get_community_func,
        get_flow,
        get_hub_nodes_func,
        get_impact_radius,
        get_knowledge_gaps_func,
        get_minimal_context,
        get_review_context,
        get_suggested_questions_func,
        get_surprising_connections_func,
        get_wiki_page_func,
        list_communities_func,
        list_flows,
        list_graph_stats,
        query_graph,
        refactor_func,
        run_postprocess,
        semantic_search_nodes,
        traverse_graph_func,
    )

_LAZY_TOOL_NAMES = frozenset({
    "apply_refactor_func",
    "build_or_update_graph",
    "cross_repo_search_func",
    "detect_changes_func",
    "embed_graph",
    "find_large_functions",
    "generate_wiki_func",
    "get_affected_flows_func",
    "get_architecture_overview_func",
    "get_bridge_nodes_func",
    "get_community_func",
    "get_docs_section",
    "get_flow",
    "get_hub_nodes_func",
    "get_impact_radius",
    "get_knowledge_gaps_func",
    "get_minimal_context",
    "get_review_context",
    "get_suggested_questions_func",
    "get_surprising_connections_func",
    "get_wiki_page_func",
    "list_communities_func",
    "list_flows",
    "list_graph_stats",
    "list_repos_func",
    "query_graph",
    "refactor_func",
    "run_postprocess",
    "semantic_search_nodes",
    "traverse_graph_func",
    "with_provenance",
})

_LAZY_PROMPT_NAMES = frozenset({
    "architecture_map_prompt",
    "debug_issue_prompt",
    "onboard_developer_prompt",
    "pre_merge_check_prompt",
    "review_changes_prompt",
})


def _resolve_attr(name: str):
    g = globals()
    if name in g:
        return g[name]
    return __getattr__(name)


def __getattr__(name: str):
    if name in _LAZY_TOOL_NAMES:
        from . import tools as _tools_mod
        val = getattr(_tools_mod, name)
        globals()[name] = val
        return val
    if name in _LAZY_PROMPT_NAMES:
        from . import prompts as _prompts_mod
        val = getattr(_prompts_mod, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

logger = logging.getLogger(__name__)

# Set once by ``main()`` before the server starts and only read after that, so
# concurrent HTTP requests can share them. Nothing per request is kept here.
_default_repo_root: str | None = None
#: ``serve --multi-repo``: every repo-scoped call must name a registered repo.
_multi_repo: bool = False


def _resolve_repo_root(repo_root: Optional[str]) -> Optional[str]:
    """Resolve repo_root for a tool call.

    Order of precedence:
    1. Explicit ``repo_root`` passed by the MCP client (highest).
    2. ``--repo`` CLI flag passed to ``code-review-graph serve``
       (captured in ``_default_repo_root``).
    3. None — the underlying impl will fall back to the server's cwd.

    With ``serve --multi-repo`` there is no fallback at all: see
    ``_registered_repo_root``.

    All MCP tools that accept ``repo_root`` should use this helper so
    ``serve --repo <X>`` applies consistently, including
    ``get_docs_section_tool``. See: #222.

    Whichever root wins, the tool body still runs ``_validate_repo_root``.
    That refuses the home folder, any folder above it and crg's state
    folder, unless ``serve --repo`` or ``CRG_REPO_ROOT`` named that root.
    """
    if _multi_repo:
        return _registered_repo_root(repo_root)
    return repo_root if repo_root else _default_repo_root


def _registered_repo_root(repo_root: Optional[str]) -> str:
    """Return the registered repository a ``--multi-repo`` call names.

    A server shared by several repositories must never guess which one
    a call means. Falling back to ``--repo`` or the server's working directory
    answered a call from a repository the client never named (#607), so a
    missing, relative or unregistered ``repo_root`` is refused with a message
    that says what to pass instead.

    The registry is read on every call, so ``register`` and ``unregister``
    apply without a restart. This check comes on top of
    ``_validate_repo_root``, which every tool body still runs.
    """
    if not repo_root:
        raise ToolError(
            "repo_root is required. This server serves several repositories "
            "(serve --multi-repo), so every call must name one: pass the "
            "absolute path of a registered repository. list_repos_tool lists them."
        )
    candidate = Path(repo_root)
    if not candidate.is_absolute():
        raise ToolError(
            "repo_root must be an absolute path on this server, got: "
            f"{_sanitize_name(repo_root)}"
        )
    try:
        wanted = candidate.resolve()
        registered = Registry().list_repos()
    except (OSError, RuntimeError, ValueError) as exc:  # a NUL byte, a symlink loop
        raise ToolError(f"repo_root cannot be checked: {exc}") from exc

    wanted_key = os.path.normcase(str(wanted))
    for entry in registered:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or not path:
            continue
        try:
            known = Path(path).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if os.path.normcase(str(known)) == wanted_key:
            return str(known)
    raise ToolError(
        f"repo_root is not a registered repository: {_sanitize_name(str(wanted))}. "
        "This server only serves registered repositories: run "
        "`code-review-graph register <path>` to add one, or call list_repos_tool "
        "to see them."
    )


#: Appended to the message a tool returns when ``CRG_TOOL_TIMEOUT`` cuts it
#: short. ``detect_changes_tool`` keeps its own, which names the two knobs that
#: actually bound change analysis.
#:
#: Deliberately hedged about argument names: this one message is shared by
#: every bounded tool, and several of them (``list_graph_stats_tool``,
#: ``get_architecture_overview_tool``) accept none of the three. Advice that
#: names a parameter the caller cannot pass is worse than no advice.
_TIMEOUT_HINT = (
    "Narrow the request with whichever of changed_files, max_depth or "
    "max_results this tool accepts, or increase CRG_TOOL_TIMEOUT."
)
_DETECT_CHANGES_TIMEOUT_HINT = (
    "Reduce scope with CRG_MAX_CHANGED_FUNCS / CRG_MAX_TRANSITIVE_FRONTIER, "
    "or increase CRG_TOOL_TIMEOUT."
)


async def _run_off_loop(work: Callable[[], dict]) -> dict:
    """Run *work* on a worker thread, on the same limiter FastMCP uses.

    ``anyio.to_thread.run_sync``, not ``asyncio.to_thread``, and the
    difference is not cosmetic. A plain ``def`` tool body is dispatched by
    FastMCP through anyio's default thread limiter (40 slots). Rewriting these
    tools as ``async def`` takes them off that limiter and onto
    ``asyncio.to_thread``'s default executor, which is capped at
    ``min(32, os.cpu_count() + 4)`` -- 8 slots on a 4-core Windows box. Making
    the server *more* likely to queue was the opposite of the point, so the
    offload stays on the limiter it came from.

    ``abandon_on_cancel=True`` keeps the semantics ``asyncio.wait_for`` needs:
    without it, cancelling the await blocks until the thread finishes anyway
    and the timeout below could never fire.
    """
    return await anyio.to_thread.run_sync(work, abandon_on_cancel=True)


async def _offload(
    tool_name: str,
    work: Callable[[], dict],
    root: str | None,
    *,
    provenance: bool = True,
    bounded: bool = True,
    timeout_hint: str = _TIMEOUT_HINT,
) -> dict:
    """Run one blocking tool body off the event loop, optionally bounded.

    Every MCP tool that reaches Git discovery, a BFS traversal, FTS, an
    embedding provider or any other multi-second work goes through here. Two
    things happen, and both matter for #262, where a tool call that is quick
    from the CLI comes back to an MCP client as error -32001:

    1. The work stays off the stdio event loop, so the server can still answer
       other requests while it runs. FastMCP's own ``run_in_thread`` default
       does this for sync tool functions today, but that is a library default
       inside a ``>=3.4.10,<5,!=4.0.*,!=4.1.0,!=4.1.1`` range, and it is not a
       promise this server's responsiveness should rest on. See #46, #136.
    2. ``CRG_TOOL_TIMEOUT``, when set above 0, bounds the call. A bounded call
       answers -- with ``status: error`` and a message naming the tool and the
       budget -- where an unbounded one just stops responding until the client
       gives up. That is the difference between a diagnosable result and
       -32001.

    Unset or 0 leaves every call unbounded, which is the historical behaviour
    and stays the default.

    Args:
        tool_name: The registered tool name, used in the timeout message.
        work: Zero-argument callable returning the tool's result dict. It runs
            on a worker thread.
        root: Resolved repository root, passed to ``with_provenance``.
        provenance: Whether to stamp the result with graph provenance. The
            stamp reads SQLite and spawns ``git rev-parse``, so it runs on the
            worker thread too, never on the event loop.
        bounded: Whether ``CRG_TOOL_TIMEOUT`` applies. **Default True, and the
            four long-running tools plus ``apply_refactor_tool`` pass False.**

            A timeout here cancels the *await*, never the thread: there is no
            way to interrupt a running parse, embed, or file rewrite from
            outside. For a read-only query that is harmless -- the abandoned
            worker computes a result nobody reads. For a tool that writes, it
            is not: ``build_or_update_graph_tool`` would report failure to the
            client while its worker kept writing ``graph.db``, and the natural
            retry would run a second concurrent update against the same
            database. ``apply_refactor_tool`` would report failure with the
            rename already applied to disk, and its retry would fail again
            with "not found or expired", leaving a modified tree and two
            errors.

            These tools were also unbounded before this helper existed, and
            ``CRG_TOOL_TIMEOUT`` is exactly what #262 tells a user to set to
            keep review calls responsive. Letting that knob quietly abort
            their builds would make the documented remedy a new bug.
        timeout_hint: Advice appended to the timeout message.
    """
    def run_fn() -> Any:
        # Resolve lazy attributes inside the worker: on a cold call the import
        # pulls in _common, the parser and the grammar package, which would
        # otherwise block the event loop before the timeout even starts.
        # Module __getattr__ never serves a bare global lookup, so every lazy
        # name the tool body reads must be in globals() before it runs.
        for name in getattr(getattr(work, "__code__", None), "co_names", ()):
            if name in _LAZY_TOOL_NAMES and name not in globals():
                _resolve_attr(name)
        if provenance:
            return _resolve_attr("with_provenance")(work(), root)
        return work()

    tool_timeout = env_int("CRG_TOOL_TIMEOUT", 0)
    if not bounded or tool_timeout <= 0:
        return await _run_off_loop(run_fn)

    try:
        return await asyncio.wait_for(_run_off_loop(run_fn), timeout=tool_timeout)
    except asyncio.TimeoutError:
        message = f"{tool_name} timed out after {tool_timeout}s. {timeout_hint}"
        error_response = {
            "status": "error",
            "error": message,
            "summary": message,
        }
        if not provenance:
            return error_response
        return await _run_off_loop(
            lambda: _resolve_attr("with_provenance")(error_response, root)
        )


# What an agent reads before it loads any of these tools: with deferred tool
# loading (Claude Code's default once many tools are installed) it sees the
# tool names and this text, nothing else, while Grep's description is always
# in context. So this text decides when the graph gets picked over text
# search. It routes by question type rather than introducing the server as a
# code-review tool, which kept agents on Grep for callers, importers and
# covering tests everywhere outside a review. Claude Code truncates server
# instructions at 2,048 characters.
SERVER_INSTRUCTIONS = (
    "Code knowledge graph of this repo (Tree-sitter AST + call / import / test edges). "
    "Use it whenever the question is about RELATIONSHIPS between pieces of code, in any "
    "phase of work - coding, debugging, planning, brainstorming, refactoring, review - "
    "not only code review:\n"
    "- who calls / references symbol X -> query_graph_tool pattern=callers_of / "
    "references_to (depth=2 for callers of callers)\n"
    "- which files import module or file X -> query_graph_tool pattern=importers_of\n"
    "- which tests cover X -> query_graph_tool pattern=tests_for\n"
    "- what breaks if X changes (blast radius) -> get_impact_radius_tool "
    "targets=[X] for a symbol, changed_files=[...] for files\n"
    "- what a diff or branch touches -> detect_changes_tool, get_review_context_tool\n"
    "- how modules depend on each other -> get_architecture_overview_tool, "
    "list_communities_tool\n"
    "- follow an execution flow -> list_flows_tool, get_flow_tool\n"
    "Graph answers include dependents reached through re-exports and barrel files that "
    "never spell the name, which text search silently misses.\n"
    "For plain text - string literals, log messages, env var names, comments, config "
    "keys - use Grep; the graph does not index text."
)

# Added under ``serve --multi-repo`` so clients know how to route calls.
MULTI_REPO_INSTRUCTIONS = (
    "\nThis server serves several repositories: pass repo_root, the absolute "
    "path of a registered repository, on calls that take repo_root. list_repos_tool lists them."
)

mcp = FastMCP(
    "code-review-graph",
    version=__version__,
    instructions=SERVER_INSTRUCTIONS,
    icons=server_icons(),
)


def _model_refusal(provider: Optional[str], model: Optional[str]) -> Optional[str]:
    """Why this call may not name *model*; the local model is the user's to set."""
    from .embeddings import tool_model_refusal

    return tool_model_refusal(provider, model)


def _refused(reason: str) -> dict:
    return {"status": "error", "error": reason, "summary": reason}


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False})
async def build_or_update_graph_tool(
    full_rebuild: bool = False,
    repo_root: Optional[str] = None,
    base: Optional[str] = None,
    postprocess: str = "full",
    recurse_submodules: Optional[bool] = None,
    embedding_provider: Optional[str] = None,
    embedding_model: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Build or incrementally update the code knowledge graph.

    Call this first to initialize the graph, or after making changes.
    By default performs an incremental update (only changed files).
    Set full_rebuild=True to re-parse every file.

    Only one build runs per repository at a time. When a commit hook or an
    editor-save hook is already building, this returns
    immediately with ``status="contended"``, ``skipped=true`` and the
    ``holder_pid`` that owns the work, rather than queueing a second parse of
    the same files behind it. It leaves a note, so that build updates the
    graph again for changes made meanwhile. From a shell,
    ``code-review-graph update --wait`` blocks instead of skipping.

    Args:
        full_rebuild: If True, re-parse all files. Default: False (incremental).
        repo_root: Repository root path. Auto-detected from current directory if omitted.
        base: Git ref to diff against for incremental updates. When omitted,
            resolves automatically to the commit the graph was last built at,
            so one update catches everything since the last sync (not just the
            latest commit). Pass an explicit ref to override.
        postprocess: Post-processing level: "full" (default), "minimal" (signatures+FTS only),
                     or "none" (skip all post-processing). Use "minimal" for faster builds.
        recurse_submodules: If True, include files from git submodules.
            When None (default), falls back to CRG_RECURSE_SUBMODULES env var.
        embedding_provider: Exact provider for an explicit post-build embedding
            refresh. Must be supplied with embedding_model. Default: disabled.
            Refreshes an existing index only: on a graph with no embeddings
            the result sets embeddings_refresh_skipped; run embed_graph_tool first.
        embedding_model: Exact model for an explicit post-build embedding
            refresh. Must be supplied with embedding_provider. Default: disabled.
            For "local", only the CRG_EMBEDDING_MODEL name is accepted.
        detail_level: "standard" (default) returns ``build_summary`` as
            fields: files no parser reads, slow or large files with the line
            that skips each in .code-review-graphignore, and a small-repo
            note. "minimal" returns it as one ``text`` string.
    """
    # The blocking full_build / incremental_update work runs on a worker
    # thread via _offload so the stdio event loop stays responsive. Without
    # it, long builds deadlocked on Windows because ProcessPoolExecutor (used
    # by parallel parsing) interacted badly with the sync handler blocking the
    # only event-loop thread. See #46, #136, #262. (Kept out of the docstring:
    # it ships to the model every session and says nothing about when to call.)
    root = _resolve_repo_root(repo_root)
    if embedding_provider and embedding_model:
        refusal = _model_refusal(embedding_provider, embedding_model)
        if refusal:
            return _refused(refusal)
    return await _offload(
        "build_or_update_graph_tool",
        lambda: shape_build_summary(
            build_or_update_graph(
                full_rebuild=full_rebuild, repo_root=root, base=base,
                postprocess=postprocess, recurse_submodules=recurse_submodules,
                embedding_provider=embedding_provider,
                embedding_model=embedding_model,
            ),
            detail_level,
        ),
        root,
        # Writes graph.db for as long as the repository takes. A timeout
        # cannot stop the worker, only stop waiting for it. See _offload.
        bounded=False,
    )


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False})
async def run_postprocess_tool(
    flows: bool = True,
    communities: bool = True,
    fts: bool = True,
    repo_root: Optional[str] = None,
    embedding_provider: Optional[str] = None,
    embedding_model: Optional[str] = None,
) -> dict:
    """Run post-processing on existing graph (flows, communities, FTS index).

    Use after building with postprocess="none" or "minimal", or to re-run
    expensive steps independently. Signatures are always computed.

    Takes the same per-repository write lock as ``build_or_update_graph_tool``.
    When a build, update or another postprocess is already running, this
    returns immediately with ``status="contended"``, ``skipped=true`` and the
    ``holder_pid``, instead of recomputing derived data for a graph that is
    still being written; retry once that write finishes.

    Args:
        flows: Run flow detection. Default: True.
        communities: Run community detection. Default: True.
        fts: Rebuild FTS index. Default: True.
        repo_root: Repository root path. Auto-detected if omitted.
        embedding_provider: Exact provider for an explicit embedding refresh.
            Must be supplied with embedding_model. Default: disabled.
            Refreshes an existing index only: on a graph with no embeddings
            the result sets embeddings_refresh_skipped; run embed_graph_tool first.
        embedding_model: Exact model for an explicit embedding refresh.
            Must be supplied with embedding_provider. Default: disabled.
            For "local", only the CRG_EMBEDDING_MODEL name is accepted.
    """
    root = _resolve_repo_root(repo_root)
    if embedding_provider and embedding_model:
        refusal = _model_refusal(embedding_provider, embedding_model)
        if refusal:
            return _refused(refusal)
    return await _offload(
        "run_postprocess_tool",
        lambda: run_postprocess(
            flows=flows, communities=communities, fts=fts, repo_root=root,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
        ),
        root,
        # Writes graph.db for as long as the repository takes. A timeout
        # cannot stop the worker, only stop waiting for it. See _offload.
        bounded=False,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_minimal_context_tool(
    task: str = "",
    changed_files: Optional[list[str]] = None,
    repo_root: Optional[str] = None,
    base: str = "HEAD~1",
) -> dict:
    """Get ultra-compact context for any task (~100 tokens). Always call this first.

    Returns graph stats, risk score, top communities/flows, and suggested
    next tools in a single compact response. Use this as the entry point
    before any other graph tool to minimize token usage. Returns
    ``status: not_ready`` with a build suggestion when the graph is missing,
    empty, or known to have been built at a different Git commit.

    Args:
        task: What you are doing (e.g. "review PR #42", "debug login timeout").
        changed_files: Explicit list of changed files. Auto-detected if omitted.
        repo_root: Repository root path. Auto-detected if omitted.
        base: Git ref for diff comparison. Default: HEAD~1.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_minimal_context_tool",
        lambda: get_minimal_context(
            task=task, changed_files=changed_files,
            repo_root=root, base=base,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_impact_radius_tool(
    changed_files: Optional[list[str]] = None,
    max_depth: int = 2,
    max_results: int = MAX_IMPACT_NODES,
    repo_root: Optional[str] = None,
    base: str = "HEAD~1",
    detail_level: str = "standard",
    resolution: str = "all",
    max_files: int = 25,
    targets: Optional[list[str]] = None,
) -> dict:
    """Analyze the blast radius of changed files or symbols: what breaks if X changes.

    Shows which functions, classes, and files are impacted by changes.
    Pass targets to start from symbols; with neither targets nor
    changed_files, the changed files are found from git.

    A target names one symbol by qualified name (``path::Class.method``) or
    plain name. A plain name that several symbols share, or that no symbol
    has, is not guessed: the answer is ``status: "ambiguous"`` or
    ``"not_found"`` with ``unresolved_targets`` listing candidates for each
    such target, a ``confidence`` note, and no radius. Re-run with a
    qualified_name from the candidates.

    An impacted node that calls or references the changed code directly also
    carries the ``call_site`` (file and line) it does so at, and
    ``unresolved_call_sites`` counts call sites that name a changed symbol but
    were never bound to it, so an empty radius is not mistaken for proof.

    Args:
        changed_files: List of changed file paths (relative to repo root).
            Auto-detected if omitted and no targets are given.
        max_depth: Number of hops to traverse in the dependency graph. Default: 2.
        max_results: How many impacted nodes to traverse to. Default: the
            CRG_MAX_IMPACT_NODES setting, or 500. Each list in the response also
            has a fixed ceiling (100 nodes, 150 edges, 200 files) so the response
            size does not grow with the repository; the omitted counts report
            the rest.
        repo_root: Repository root path. Auto-detected if omitted.
        base: Git ref for auto-detecting changes. Default: HEAD~1.
        detail_level: "standard" for graph records, "minimal" for a summary,
            "compact" for ranked repo-relative file paths without node/edge records.
        max_files: File display limit in compact mode (default 25, maximum 200).
            Does not reduce the graph traversal budget set by max_results.
        resolution: "all" (default) or "direct" to traverse only calls bound to an indexed node.
        targets: Up to 50 symbols to start from, by qualified name or plain
            name. A class brings its methods. A symbol that is all of its file
            gives the same radius as that file. Taken together with
            changed_files when both are given. An empty list counts as not
            given.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_impact_radius_tool",
        lambda: get_impact_radius(
            changed_files=changed_files, max_depth=max_depth,
            max_results=max_results,
            repo_root=root, base=base, detail_level=detail_level,
            resolution=resolution, max_files=max_files, targets=targets,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def query_graph_tool(
    pattern: str,
    target: str,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    max_results: int = 100,
    resolution: str = "all",
    to: Optional[str] = None,
    depth: int = 1,
) -> dict:
    """Run a predefined graph query to explore code relationships.

    Available patterns:
    - callers_of: Find functions that call the target
    - references_to: Find nodes that reference the target
    - callees_of: Find functions called by the target
    - imports_of: Find what the target imports
    - importers_of: Find files that import the target
    - children_of: Find nodes contained in a file or class
    - tests_for: Find tests for the target
    - inheritors_of: Find classes inheriting from the target
    - triggers_of: Find methods invoked by a scheduler or other trigger
    - triggered_by: Find schedulers or other triggers that invoke the target
    - publishers_of: Find methods that publish an event
    - listeners_of: Find methods that listen for an event
    - advises: Find methods an AOP advice targets via its pointcut
    - advised_by: Find AOP advice methods that intercept the target
    - handlers_of: Find methods that handle an endpoint
    - endpoints_for: Find endpoints handled by a method
    - consumers_of: Find classes that consume a Spring configuration property
    - file_summary: Get all nodes in a file
    - path_to: Find how the target reaches ``to``, one row per hop

    callers_of, callees_of and references_to return one row per call site, each
    carrying the ``call_site`` (file and line) the call is written at, plus a
    ``resolution_split`` saying how many of those call sites are bound to an
    indexed node and how many are bare-name matches. When some are bare-name
    matches, ``confidence`` says so in one short sentence.

    callers_of and callees_of take ``depth`` to walk more than one hop:
    depth=2 adds callers of callers. Rows past the first hop carry ``depth``
    and ``via`` (the node one hop nearer the target), one row per node, at its
    nearest hop, so a cycle stops instead of repeating. A row counts as
    a guess when any hop on its way is one. For "what breaks if X changes",
    get_impact_radius_tool(targets=[X]) also follows imports, inheritance and
    tests.

    path_to picks the route whose weakest hop is strongest. Each hop's
    ``certainty`` says how it was bound: ``direct`` to that node, ``unique_name``
    through a bare name one symbol has, or ``shared_name`` through one several
    share. ``weakest_hop`` names the hop to check first.

    Args:
        pattern: Query pattern name (see above).
        target: Node name, qualified name, or file path to query. A full name
            that one non-test symbol has resolves to it; otherwise the answer
            is "ambiguous" and lists qualified names to choose from.
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" for full output, "minimal" for compact summary,
            "terse" for one "<path>:<line>  <name>" row per hit, path from the
            repo root (for callers_of and references_to, the line is the call
            site). Send <path>::<name> from a row back as a target, or the path
            alone for a file's row. A row whose name ends in "(unresolved)",
            such as a call to len, names no node: it shows where the name is
            used and cannot be sent back. callees_of and imports_of rows show
            where the node reached starts, so a node called or imported more
            than once is one row; there result_count counts rows, and the
            summary says how many repeats were dropped. Default: standard.
        max_results: Maximum results to return. Default: 100. At most 5 with
            "minimal" and 200 with "terse".
        resolution: "all" (default), "direct" for only calls bound to an indexed
            node, or "unresolved" for only the bare-name matches.
        to: For path_to, the node name, qualified name, or file path to reach.
        depth: For callers_of and callees_of, hops to walk. Default 1. More
            than 5 is cut to 5 and ``depth_capped`` says so. Past one hop a
            reply shows at most 100 rows; ``results_omitted`` counts the rest.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "query_graph_tool",
        lambda: query_graph(
            pattern=pattern, target=target, repo_root=root,
            detail_level=detail_level, max_results=max_results,
            resolution=resolution, to=to, depth=depth,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_review_context_tool(
    changed_files: Optional[list[str]] = None,
    max_depth: int = 2,
    include_source: bool = True,
    max_lines_per_file: int = 200,
    repo_root: Optional[str] = None,
    base: str = "HEAD~1",
    detail_level: str = "standard",
    max_results: int = 100,
    max_files: int = 25,
) -> dict:
    """Generate a focused, token-efficient review context for code changes.

    Combines impact analysis with source snippets and review guidance.
    Use this for comprehensive code reviews.

    Args:
        changed_files: Files to review. Auto-detected from git diff if omitted.
        max_depth: Impact radius depth. Default: 2.
        include_source: Include source code snippets. Default: True.
        max_lines_per_file: Max source lines per file. Default: 200.
        repo_root: Repository root path. Auto-detected if omitted.
        base: Git ref for change detection. Default: HEAD~1.
        detail_level: "standard" for full output, "minimal" for
            token-efficient summary. Default: standard.
        max_results: Maximum graph nodes per list and edges to return.
            Default: 50. Each list reports its untruncated ``*_total``.
        max_files: Maximum files listed and given source snippets.
            Default: 25. Snippets share an 800-line budget.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_review_context_tool",
        lambda: get_review_context(
            changed_files=changed_files, max_depth=max_depth,
            include_source=include_source, max_lines_per_file=max_lines_per_file,
            repo_root=root, base=base, detail_level=detail_level,
            max_results=max_results, max_files=max_files,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def semantic_search_nodes_tool(
    query: str,
    kind: Optional[str] = None,
    limit: int = 20,
    repo_root: Optional[str] = None,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    detail_level: str = "standard",
    include_source: bool = False,
    expand_neighbors: bool = False,
    max_source_lines: int = 60,
) -> dict:
    """Search for code entities by name, keyword, or semantic similarity.

    Uses vector embeddings for semantic search when available (run embed_graph_tool
    first, with a provider of your choice: "local" needs sentence-transformers,
    "openai" / "google" / "minimax" / "voyage" need their respective env vars).
    Falls back to FTS5 / keyword matching when no matching embeddings exist for
    the given provider.

    Args:
        query: Search string to match against node names.
        kind: Optional filter: File, Class, Function, Type, Test, YamlPath,
              DocSection, Variable, Output, or JsonPath. Liquid Output nodes
              are found only by asking for that kind.
        limit: Maximum results. Default: 20. At most 100, or 5 with
               detail_level "minimal". ``total`` counts the matches ranked.
        repo_root: Repository root path. Auto-detected if omitted.
        model: Cloud providers: the model that made the vectors, falling back
               to CRG_OPENAI_MODEL (openai) or CRG_VOYAGE_MODEL (voyage). The
               local model is always CRG_EMBEDDING_MODEL; another name is
               ignored with a warning.
        provider: Embedding provider: "local" (default), "openai", "google",
                  "minimax", or "voyage". Must match the provider used during
                  embed_graph.
        detail_level: "standard" for full output, "minimal" for compact summary,
                      "terse" for one "<path>:<line>  <name>" row per hit, path
                      from the repo root. Default: standard.
        include_source: Return the source of each hit alongside its location,
                        so you can answer without opening the files. Costs
                        tokens; leave off when you only need locations.
                        Ignored when detail_level is "minimal" or "terse".
                        Default: False.
        expand_neighbors: With include_source, also return each top hit's direct
                          callers and callees with their source, so one call
                          answers "how does X work". Default: False.
        max_source_lines: With include_source, the most lines per snippet
                          (1-60). Default: 60.
    """
    root = _resolve_repo_root(repo_root)
    refusal = _model_refusal(provider, model)
    if refusal:
        model = None
    result = await _offload(
        "semantic_search_nodes_tool",
        lambda: semantic_search_nodes(
            query=query, kind=kind, limit=limit, repo_root=root,
            model=model, provider=provider, detail_level=detail_level,
            include_source=include_source, expand_neighbors=expand_neighbors,
            max_source_lines=max_source_lines,
        ),
        root,
    )
    if refusal:
        result.setdefault("warnings", []).append(refusal)
    return result


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True})
async def embed_graph_tool(
    repo_root: Optional[str] = None,
    model: Optional[str] = None,
    provider: Optional[str] = None,
) -> dict:
    """Compute vector embeddings for all graph nodes to enable semantic search.

    Afterwards semantic_search_nodes_tool ranks by vector similarity instead
    of keyword matching. Changing the model or provider re-embeds every node.
    The local provider needs: pip install "code-review-graph[embeddings]".

    Args:
        repo_root: Repository root path. Auto-detected if omitted.
        model: openai / google / voyage: that provider's model ID, falling
               back to CRG_OPENAI_MODEL or CRG_VOYAGE_MODEL. The local model is
               always CRG_EMBEDDING_MODEL (default all-MiniLM-L6-v2); another
               name is refused.
        provider: "local" (default), "openai", "google", "minimax", or
                  "voyage". "openai" accepts any OpenAI-compatible endpoint
                  and needs CRG_OPENAI_BASE_URL + CRG_OPENAI_API_KEY;
                  "voyage" needs VOYAGE_API_KEY.
    """
    # The blocking sentence-transformers / Gemini / HTTP inference runs on a
    # worker thread via _offload so the stdio event loop stays responsive.
    # Without it, embedding a large graph silently hangs the MCP server on
    # Windows. See #46, #136, #262. (Kept out of the docstring: it ships to
    # the model in every session and tells it nothing about when to call.)
    root = _resolve_repo_root(repo_root)
    refusal = _model_refusal(provider, model)
    if refusal:
        return _refused(refusal)
    return await _offload(
        "embed_graph_tool",
        lambda: embed_graph(
            repo_root=root, model=model, provider=provider,
        ),
        root,
        bounded=False,  # writes embeddings; minutes is normal. See _offload.
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def list_graph_stats_tool(
    repo_root: Optional[str] = None,
) -> dict:
    """Get aggregate statistics about the code knowledge graph.

    Shows total nodes, edges, languages, files, and last update time.
    Useful for checking if the graph is built and up to date.

    Args:
        repo_root: Repository root path. Auto-detected if omitted.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "list_graph_stats_tool",
        lambda: list_graph_stats(repo_root=root),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
def get_docs_section_tool(
    section_name: str,
    repo_root: Optional[str] = None,
) -> dict:
    """Get a specific section from the LLM-optimized documentation reference.

    Returns only the requested section content for minimal token usage.
    Use this before answering any user question about the plugin.

    One of the two tools that stay synchronous: it reads one bundled
    Markdown file and touches neither the graph database nor Git, so there
    is nothing here that can hold the event loop for seconds. See
    ``_offload`` for the tools that do.

    Available sections: usage, review-delta, review-pr, commands, legal,
    watch, embeddings, languages, troubleshooting.

    Args:
        section_name: The section to retrieve (e.g. "review-delta", "usage").
        repo_root: Repository root path. Auto-detected if omitted.
    """
    return _resolve_attr("get_docs_section")(
        section_name=section_name,
        repo_root=_resolve_repo_root(repo_root),
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def find_large_functions_tool(
    min_lines: int = 50,
    kind: Optional[str] = None,
    file_path_pattern: Optional[str] = None,
    limit: int = 50,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Find functions, classes, or files exceeding a line-count threshold.

    Useful for decomposition audits, code quality checks, and enforcing
    size limits during code review. Results are ordered by line count.

    Args:
        min_lines: Minimum line count to flag. Default: 50.
        kind: Optional filter: Function, Class, File, Test, YamlPath, DocSection,
            or JsonPath.
        file_path_pattern: Filter by file path substring (e.g. "components/").
        limit: Maximum results. Default: 50. At most 100, or 25 with
            detail_level "minimal". ``total`` always counts every match.
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" for full rows, "minimal" for fewer, smaller rows.
            Default: standard.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "find_large_functions_tool",
        lambda: find_large_functions(
            min_lines=min_lines, kind=kind, file_path_pattern=file_path_pattern,
            limit=limit, repo_root=root, detail_level=detail_level,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def list_flows_tool(
    sort_by: str = "criticality",
    limit: int = 50,
    kind: Optional[str] = None,
    detail_level: str = "standard",
    repo_root: Optional[str] = None,
) -> dict:
    """List execution flows in the codebase, sorted by criticality.

    Each flow represents a call chain starting from an entry point
    (HTTP handler, CLI command, test function, etc.). Use this to
    understand the main execution paths through the codebase.

    Args:
        sort_by: Sort column: criticality, depth, node_count, file_count, or name.
        limit: Maximum flows to return. Default: 50.
        kind: Optional filter by entry point kind (e.g. "Test", "Function").
        detail_level: "standard" (default) returns full flow data; "minimal"
                      returns only name, criticality, and node_count per flow.
        repo_root: Repository root path. Auto-detected if omitted.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "list_flows_tool",
        lambda: list_flows(
            repo_root=root, sort_by=sort_by, limit=limit, kind=kind,
            detail_level=detail_level,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_flow_tool(
    flow_id: Optional[int] = None,
    flow_name: Optional[str] = None,
    include_source: bool = False,
    repo_root: Optional[str] = None,
    max_steps: int = 50,
    max_source_lines: int = 400,
) -> dict:
    """Get detailed information about a single execution flow.

    Returns the full call path with each step's function name, file, and
    line numbers. Optionally includes source code snippets for each step.

    Provide either flow_id (from list_flows_tool) or flow_name to search by name.

    Args:
        flow_id: Database ID of the flow.
        flow_name: Name to search for (partial match). Ignored if flow_id given.
        include_source: Include source code snippets for each step. Default: False.
        repo_root: Repository root path. Auto-detected if omitted.
        max_steps: Maximum steps to return; flow.total_steps reports the
            full count. Default: 50.
        max_source_lines: Total source lines across all steps when
            include_source is set. Default: 400.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_flow_tool",
        lambda: get_flow(
            flow_id=flow_id, flow_name=flow_name,
            include_source=include_source, repo_root=root,
            max_steps=max_steps, max_source_lines=max_source_lines,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_affected_flows_tool(
    changed_files: Optional[list[str]] = None,
    base: str = "HEAD~1",
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    max_flows: int = 50,
) -> dict:
    """Find execution flows affected by changed files.

    Identifies which execution flows pass through nodes in the changed files.
    Useful during code review to understand which user-facing or critical paths
    are impacted by a change. Auto-detects changed files from git if not specified.

    Args:
        changed_files: List of changed file paths (relative to repo root). Auto-detected if omitted.
        base: Git ref for auto-detecting changes. Default: HEAD~1.
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" for full step details, "minimal" for per-flow
            metadata only. Default: standard.
        max_flows: Maximum flows to return; total reports the full count.
            Default: 50. Pass 0 for no caller limit. Standard mode
            additionally caps visible flows at 25 and minimal mode at 500,
            because a standard flow costs ~980 tokens against ~18 minimal.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_affected_flows_tool",
        lambda: get_affected_flows_func(
            changed_files=changed_files, base=base, repo_root=root,
            detail_level=detail_level, max_flows=max_flows,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def list_communities_tool(
    sort_by: str = "size",
    min_size: int = 0,
    detail_level: str = "standard",
    repo_root: Optional[str] = None,
    max_results: int = 50,
    max_members: int = 10,
) -> dict:
    """List detected code communities in the codebase.

    Each community represents a cluster of related code entities (functions,
    classes) detected via the Leiden algorithm or file-based grouping.
    Use this to understand the high-level structure of the codebase.

    Args:
        sort_by: Sort column: size, cohesion, or name.
        min_size: Minimum community size to include. Default: 0.
        detail_level: "standard" (default) returns full community data;
                      "minimal" returns only name, size, and cohesion
                      per community.
        repo_root: Repository root path. Auto-detected if omitted.
        max_results: Maximum communities to return; total reports the full
            count. Default: 50.
        max_members: Maximum member names listed per community in standard
            mode. Each community's size still reports its true member
            count. Default: 10.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "list_communities_tool",
        lambda: list_communities_func(
            repo_root=root, sort_by=sort_by, min_size=min_size,
            detail_level=detail_level, max_results=max_results,
            max_members=max_members,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_community_tool(
    community_name: Optional[str] = None,
    community_id: Optional[int] = None,
    include_members: bool = False,
    repo_root: Optional[str] = None,
    max_members: int = 25,
) -> dict:
    """Get detailed information about a single code community.

    Returns community metadata including size, cohesion, dominant language,
    and member list. Optionally includes full node details for each member.

    Provide either community_id (from list_communities_tool) or community_name
    to search by name.

    Args:
        community_name: Name to search for (partial match). Ignored if community_id given.
        community_id: Database ID of the community.
        include_members: Include full member node details. Default: False.
        repo_root: Repository root path. Auto-detected if omitted.
        max_members: Maximum member entries to include; the community's
            size still reports its true member count and
            members_truncated marks the cut. Default: 25.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_community_tool",
        lambda: get_community_func(
            community_name=community_name, community_id=community_id,
            include_members=include_members, repo_root=root,
            max_members=max_members,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_architecture_overview_tool(
    repo_root: Optional[str] = None,
    detail_level: str = "minimal",
    max_results: int = 100,
    max_members: int = 10,
) -> dict:
    """Generate an architecture overview based on community structure.

    Builds a high-level view of the codebase architecture by analyzing
    community boundaries and cross-community coupling. Includes warnings
    for high coupling between communities.

    Args:
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "minimal" (default) drops community member lists
                      and aggregates cross-community edges to one row per
                      community pair (typical reduction: 600KB -> <5KB);
                      "standard" returns full per-edge detail.
        max_results: Maximum cross-community rows and warnings to return;
            cross_community_edges_total reports the full count. Default: 100.
        max_members: Maximum member names per community in standard mode.
            Default: 10.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_architecture_overview_tool",
        lambda: get_architecture_overview_func(
            repo_root=root,
            detail_level=detail_level,
            max_results=max_results,
            max_members=max_members,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def detect_changes_tool(
    base: str = "HEAD~1",
    changed_files: Optional[list[str]] = None,
    include_source: bool = False,
    max_depth: int = 2,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
    max_results: int = 25,
    max_flows: int = 20,
) -> dict:
    """Detect changes and produce risk-scored, priority-ordered review guidance.

    Primary tool for code review. Maps git diffs to affected functions,
    YAML paths, flows, communities, and test coverage gaps. Returns risk
    scores and prioritized review items. Functions and classes the diff
    deleted are listed in removed_symbols with what still uses them.
    Markdown and RST sections that name a changed or removed symbol, and
    that the diff does not edit, are listed in doc_sections: docs to check.
    Replaces get_review_context for change-aware reviews.

    Args:
        base: Git ref to diff against. Default: HEAD~1.
        changed_files: List of changed file paths (relative to repo root). Auto-detected if omitted.
        include_source: Include source code snippets for changed functions. Default: False.
        max_depth: Impact radius depth for BFS traversal. Default: 2.
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" for full output, "minimal" for
            token-efficient summary. Default: standard.
        max_results: Maximum changed functions, YAML paths, test gaps, and changed files
            to return; the matching *_total fields report the full counts.
            Default: 25.
        max_flows: Maximum affected flows to embed. Embedded flows carry
            per-flow metadata only — use get_affected_flows_tool for step
            detail. Default: 20.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "detect_changes_tool",
        lambda: detect_changes_func(
            base=base, changed_files=changed_files,
            include_source=include_source, max_depth=max_depth,
            repo_root=root, detail_level=detail_level,
            max_results=max_results, max_flows=max_flows,
        ),
        root,
        timeout_hint=_DETECT_CHANGES_TIMEOUT_HINT,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def refactor_tool(
    mode: str = "rename",
    old_name: Optional[str] = None,
    new_name: Optional[str] = None,
    kind: Optional[str] = None,
    file_pattern: Optional[str] = None,
    repo_root: Optional[str] = None,
    max_results: int = 50,
    detail_level: str = "standard",
) -> dict:
    """Graph-powered refactoring operations.

    Unified entry point for rename previews, dead code detection, and
    refactoring suggestions.

    Modes:
    - rename: Preview renaming a symbol. Returns an edit list and a refactor_id
      to pass to apply_refactor_tool. Requires old_name and new_name. Doc
      sections that name the symbol are listed in doc_sections and are not
      edited.
    - dead_code: Find unreferenced functions/classes (no callers, tests, or
      importers, and not entry points).
    - suggest: Get community-driven refactoring suggestions (move misplaced
      functions, remove dead code).

    Args:
        mode: Operation mode: "rename", "dead_code", or "suggest".
        old_name: (rename) Current symbol name to rename.
        new_name: (rename) Desired new name for the symbol.
        kind: (dead_code) Optional filter: Function or Class.
        file_pattern: (dead_code) Filter by file path substring.
        repo_root: Repository root path. Auto-detected if omitted.
        max_results: Maximum edits/symbols/suggestions in the response;
            total reports the full count. The stored rename preview keeps
            every edit, so apply_refactor_tool still applies them all.
            Default: 50.
        detail_level: "standard" for full records, "minimal" for
            identifying fields only. Default: standard.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "refactor_tool",
        lambda: refactor_func(
            mode=mode, old_name=old_name, new_name=new_name,
            kind=kind, file_pattern=file_pattern, repo_root=root,
            max_results=max_results, detail_level=detail_level,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True})
async def apply_refactor_tool(
    refactor_id: str,
    repo_root: Optional[str] = None,
    dry_run: bool = False,
    max_diff_files: int = 25,
) -> dict:
    """Apply a previously previewed refactoring to source files.

    Takes a refactor_id from a prior refactor_tool(mode="rename") call and
    applies the exact string replacements to the target files. Previews
    expire after 10 minutes.

    Security: All edit paths are validated to be within the repo root.
    Only exact string replacements are performed (no regex, no eval).

    Args:
        refactor_id: The refactor ID from refactor_tool's response.
        repo_root: Repository root path. Auto-detected if omitted.
        dry_run: If True, return a unified diff of what would change
            without touching any files. The refactor_id remains valid so
            the same preview can be applied in a follow-up call without
            dry_run. Use this for a human-in-the-loop review before
            committing changes to disk. See: #176
        max_diff_files: Maximum per-file diffs to include in a dry run.
            would_modify still lists every file. Default: 25.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "apply_refactor_tool",
        lambda: apply_refactor_func(
            refactor_id=refactor_id, repo_root=root,
            dry_run=dry_run, max_diff_files=max_diff_files,
        ),
        root,
        # Rewrites source files. Reporting a timeout while the rename lands
        # anyway leaves the caller a modified tree and a retry that cannot
        # work: the refactor id is consumed. See _offload.
        bounded=False,
    )


@mcp.tool(annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True})
async def generate_wiki_tool(
    repo_root: Optional[str] = None,
    force: bool = False,
) -> dict:
    """Generate a markdown wiki from the code community structure.

    Creates a wiki page for each detected community and an index page.
    Pages are written to .code-review-graph/wiki/ inside the repository.
    Only regenerates pages whose content has changed unless force=True.

    Args:
        repo_root: Repository root path. Auto-detected if omitted.
        force: If True, regenerate all pages even if content unchanged. Default: False.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "generate_wiki_tool",
        lambda: generate_wiki_func(
            repo_root=root, force=force,
        ),
        root,
        bounded=False,  # writes the wiki tree; minutes is normal. See _offload.
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_wiki_page_tool(
    community_name: str,
    repo_root: Optional[str] = None,
    max_chars: int = 20000,
) -> dict:
    """Retrieve a specific wiki page by community name.

    Returns the markdown content of the wiki page for the given community.
    The wiki must have been generated first via generate_wiki_tool.

    Args:
        community_name: Community name to look up.
        repo_root: Repository root path. Auto-detected if omitted.
        max_chars: Maximum characters of page content to return;
            total_chars reports the real length. Default: 20000.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_wiki_page_tool",
        lambda: get_wiki_page_func(
            community_name=community_name, repo_root=root,
            max_chars=max_chars,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_hub_nodes_tool(
    top_n: int = 10,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Find the most connected nodes in the codebase (architectural hotspots).

    Hub nodes have the highest total degree (in + out edges). Changes to
    them have disproportionate blast radius. Excludes File nodes.

    Args:
        top_n: Number of top hubs to return (capped at 100). Default: 10.
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" for full node data, "minimal" for name,
            kind, and total_degree only. Default: standard.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_hub_nodes_tool",
        lambda: get_hub_nodes_func(
            repo_root=root, top_n=top_n, detail_level=detail_level,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_bridge_nodes_tool(
    top_n: int = 10,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Find architectural chokepoints via betweenness centrality.

    Bridge nodes sit on shortest paths between many node pairs.
    If they break, multiple code regions lose connectivity.
    Uses sampling approximation for graphs > 5000 nodes.

    Args:
        top_n: Number of top bridges to return (capped at 100). Default: 10.
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" for full node data, "minimal" for name,
            kind, and betweenness only. Default: standard.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_bridge_nodes_tool",
        lambda: get_bridge_nodes_func(
            repo_root=root, top_n=top_n, detail_level=detail_level,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_knowledge_gaps_tool(
    repo_root: Optional[str] = None,
    max_per_category: int = 15,
    detail_level: str = "standard",
) -> dict:
    """Identify structural weaknesses in the codebase graph.

    Finds isolated nodes (disconnected), thin communities (< 3 members),
    untested hotspots (high-degree nodes without test coverage), single-file
    communities, and import cycles (files that import each other; load_time
    says whether a loop can fail as the files load).

    Args:
        repo_root: Repository root path. Auto-detected if omitted.
        max_per_category: Maximum entries per gap category; summary and
            total_gaps still report the untruncated counts. Default: 15.
        detail_level: "standard" for full gap records, "minimal" to drop
            file paths. Default: standard.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_knowledge_gaps_tool",
        lambda: get_knowledge_gaps_func(
            repo_root=root, max_per_category=max_per_category,
            detail_level=detail_level,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_surprising_connections_tool(
    top_n: int = 15,
    repo_root: Optional[str] = None,
    detail_level: str = "standard",
) -> dict:
    """Find unexpected architectural coupling via composite surprise scoring.

    Scores edges by: cross-community (+0.3), cross-language (+0.2),
    peripheral-to-hub (+0.2), cross-test-boundary (+0.15), and
    unusual edge kinds (+0.15).

    Args:
        top_n: Number of top surprises to return (capped at 100). Default: 15.
        repo_root: Repository root path. Auto-detected if omitted.
        detail_level: "standard" for full edge records, "minimal" for
            source, target, kind, and score only. Default: standard.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_surprising_connections_tool",
        lambda: get_surprising_connections_func(
            repo_root=root, top_n=top_n, detail_level=detail_level,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def get_suggested_questions_tool(
    repo_root: Optional[str] = None,
) -> dict:
    """Auto-generate review questions from graph analysis.

    Produces prioritized questions about: bridge nodes needing tests,
    untested hub nodes, surprising cross-community coupling, thin
    communities, and untested hotspots.

    Args:
        repo_root: Repository root path. Auto-detected if omitted.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "get_suggested_questions_tool",
        lambda: get_suggested_questions_func(
            repo_root=root,
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
async def traverse_graph_tool(
    query: str,
    mode: str = "bfs",
    depth: int = 3,
    token_budget: int = 2000,
    repo_root: Optional[str] = None,
) -> dict:
    """BFS/DFS traversal from best-matching node with token budget.

    Free-form graph exploration: finds the node best matching your
    query, then traverses outward via BFS or DFS up to the given
    depth, collecting connected nodes within the token budget.

    Args:
        query: Search string to find the starting node.
        mode: Traversal mode: "bfs" (breadth-first) or "dfs"
            (depth-first). Default: bfs.
        depth: Max traversal depth (1-6). Default: 3.
        token_budget: Approximate token limit for results, at most 10000.
            The walk stops when it runs out. Default: 2000.
        repo_root: Repository root path. Auto-detected if omitted.
    """
    root = _resolve_repo_root(repo_root)
    return await _offload(
        "traverse_graph_tool",
        lambda: traverse_graph_func(
            query=query, mode=mode, depth=depth,
            token_budget=token_budget,
            repo_root=root or "",
        ),
        root,
    )


@mcp.tool(annotations={"readOnlyHint": True})
def list_repos_tool() -> dict:
    """List all registered repositories in the multi-repo registry.

    Returns the list of repos registered at ~/.code-review-graph/registry.json.
    Use the CLI 'register' command to add repos.

    Stays synchronous: one small JSON read, no graph database and no Git.
    """
    return _resolve_attr("list_repos_func")()


@mcp.tool(annotations={"readOnlyHint": True})
async def cross_repo_search_tool(
    query: str,
    kind: Optional[str] = None,
    limit: int = 20,
    max_results: int = 50,
    repos: Optional[list[str]] = None,
) -> dict:
    """Search for code entities across registered repositories.

    Runs hybrid search on each searched repo's graph database and interleaves
    results by repository-local rank. Equal ranks follow registry order, and up
    to ``limit`` results per searched repo may be returned. Register repos first
    with the CLI 'register' command.

    Args:
        query: Search string to match against node names.
        kind: Optional filter: File, Class, Function, Type, Test, YamlPath,
            DocSection, or JsonPath.
        limit: Maximum results per repo. Default: 20.
        max_results: Maximum merged results across searched repos; total
            reports the untruncated merged count. Default: 50.
        repos: Optional repo aliases or folder names to search. Default: every
            registered repo. Use it when the registry spans unrelated products
            and only some of them can answer the question. Matching is exact
            and case-sensitive, and paths are not accepted. Names matching no
            registry entry come back in ``unknown``; a name matching several
            entries selects all of them and is listed in ``ambiguous``.
    """
    return await _offload(
        "cross_repo_search_tool",
        lambda: cross_repo_search_func(
            query=query, kind=kind, limit=limit, max_results=max_results,
            repos=repos,
        ),
        None,
        provenance=False,
    )


@mcp.prompt()
def review_changes(base: str = "HEAD~1") -> list[Message]:
    """Pre-commit review workflow using detect_changes, affected_flows, and test gaps.

    Produces a structured code review with risk levels and actionable findings.

    Args:
        base: Git ref to diff against. Default: HEAD~1.
    """
    return _resolve_attr("review_changes_prompt")(base=base)


@mcp.prompt()
def architecture_map() -> list[Message]:
    """Architecture documentation using communities, flows, and Mermaid diagrams.

    Generates a comprehensive architecture map with module summaries and coupling warnings.
    """
    return _resolve_attr("architecture_map_prompt")()


@mcp.prompt()
def debug_issue(description: str = "") -> list[Message]:
    """Guided debugging using search, flow tracing, and recent changes.

    Systematic debugging workflow that traces execution paths and identifies root causes.

    Args:
        description: Description of the issue to debug.
    """
    return _resolve_attr("debug_issue_prompt")(description=description)


@mcp.prompt()
def onboard_developer() -> list[Message]:
    """New developer orientation using stats, architecture, and critical flows.

    Creates an onboarding guide covering codebase structure, key modules, and patterns.
    """
    return _resolve_attr("onboard_developer_prompt")()


@mcp.prompt()
def pre_merge_check(base: str = "HEAD~1") -> list[Message]:
    """PR readiness check with risk scoring, test gaps, and dead code detection.

    Produces a merge readiness report with risk assessment and recommendations.

    Args:
        base: Git ref to diff against. Default: HEAD~1.
    """
    return _resolve_attr("pre_merge_check_prompt")(base=base)


def _apply_tool_filter(tools: str | None = None) -> None:
    """Remove tools not listed in the allow-list.

    Accepts a comma-separated string of tool names to keep.  When set,
    every registered MCP tool whose name is **not** in the list is
    removed via ``FastMCP.remove_tool()``.

    The allow-list can be supplied in two ways (first match wins):

    1. ``tools`` argument (from ``serve --tools ...``).
    2. ``CRG_TOOLS`` environment variable.

    When neither is set, all tools remain available.

    This is useful for token-constrained environments: CRG exposes 28+
    tools by default (~8k description tokens per LLM turn).  Filtering
    to a working set of 5-10 tools can reduce overhead by 70-85%.

    Example::

        # via CLI
        code-review-graph serve --tools query_graph_tool,semantic_search_nodes_tool

        # via env var
        CRG_TOOLS=query_graph_tool,semantic_search_nodes_tool
    """
    import asyncio

    raw = tools or os.environ.get("CRG_TOOLS")
    if not raw:
        return
    allowed = {t.strip() for t in raw.split(",") if t.strip()}
    if not allowed:
        return
    # FastMCP >=3 exposes tool enumeration via the async ``list_tools``
    # method.  ``_apply_tool_filter`` is typically called from
    # ``main()`` before the MCP event loop starts, but tests may invoke
    # it from within a running event loop — in that case ``asyncio.run``
    # raises ``RuntimeError``.  Fall back to running the coroutine on a
    # dedicated short-lived loop in a worker thread.  Earlier code path
    # relied on ``mcp._tool_manager._tools`` which is a private
    # attribute that was removed in fastmcp>=3.0.
    def _list_tool_names() -> list[str]:
        coro_factory = mcp.list_tools
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return [t.name for t in asyncio.run(coro_factory())]
        import concurrent.futures

        def _runner() -> list[str]:
            return [t.name for t in asyncio.run(coro_factory())]

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_runner).result()

    for name in _list_tool_names():
        if name not in allowed:
            mcp.local_provider.remove_tool(name)



def _remote_bind_warning(
    host: str, port: int, *, multi_repo: bool = False, allowed_hosts: Iterable[str] = ()
) -> str:
    """The warning ``serve --http --allow-remote`` prints for a bind beyond localhost."""
    shown = f"[{host}]" if ":" in host else host
    if multi_repo:
        reach = "Calls can name any registered repository."
    else:
        reach = (
            "Calls are not kept to the served repository: repo_root can name any "
            "folder on this machine that holds .git, .svn or .code-review-graph "
            "(use --multi-repo to keep calls to registered repositories)."
        )
    ways = ["an IP address", "localhost", "the --host name", *allowed_hosts]
    return (
        f"Warning: the MCP server is listening on {shown}:{port}, which is not "
        "localhost. Anyone who can reach it can run every tool, including the ones "
        f"that write files and load models, and there is no login. {reach} Use this "
        f"only on a network you trust. Clients must connect by {', '.join(ways[:-1])} "
        f"or {ways[-1]}; add other names with --allow-host."
    )


#: Printed when ``--allow-remote`` is given but the bind is localhost anyway.
_ALLOW_REMOTE_UNUSED_NOTE = (
    "Note: the server listens on localhost only, so --allow-remote changes nothing. "
    "Pass --host (for example 0.0.0.0) to listen beyond localhost."
)


def main(
    repo_root: str | None = None,
    tools: str | None = None,
    auto_watch: bool = False,
    *,
    transport: str = "stdio",
    host: str | None = None,
    port: int | None = None,
    multi_repo: bool = False,
    allow_remote: bool = False,
    allowed_hosts: Iterable[str] = (),
) -> None:
    """Run the MCP server (stdio or HTTP).

    On Windows, Python 3.8+ defaults to ``ProactorEventLoop``, which
    interacts poorly with ``concurrent.futures.ProcessPoolExecutor``
    (used by ``full_build``) over a stdio MCP transport — the combination
    produces silent hangs on ``build_or_update_graph_tool`` and
    ``embed_graph_tool``. Switching to ``WindowsSelectorEventLoopPolicy``
    before fastmcp starts its loop avoids the deadlock.
    See: #46, #136

    Args:
        repo_root: Default repository root for all tool calls.
        tools: Comma-separated list of tool names to expose.
            Falls back to ``CRG_TOOLS`` env var.  When unset, all
            tools are available.
        auto_watch: Start filesystem watcher in a background daemon thread
            while the MCP server runs.
        transport: ``"stdio"`` (default) or ``"streamable-http"`` for local HTTP.
        host: Bind address when using HTTP (required for HTTP; set by CLI).
        port: Port when using HTTP (required for HTTP; set by CLI).
        multi_repo: Serve the registered repositories over stdio or HTTP.
            Repo-scoped calls must name one in ``repo_root``; there is no default.
        allow_remote: Allow an HTTP ``host`` that is not localhost. Anyone who
            can reach it can run every tool, so it is refused without this.
        allowed_hosts: Extra names clients may use in ``Host`` on such a bind,
            such as a container service name (``serve --allow-host``).
    """
    global _default_repo_root, _multi_repo
    from .http_origin_guard import is_loopback_bind, normalize_allowed_host

    # Check the names before any global state changes. One bare string is one
    # name, not a list of letters.
    if isinstance(allowed_hosts, str):
        allowed_hosts = (allowed_hosts,)
    extra_names = tuple(dict.fromkeys(normalize_allowed_host(name) for name in allowed_hosts))

    remote_bind = (
        transport == "streamable-http" and host is not None and not is_loopback_bind(host)
    )
    if remote_bind and not allow_remote:
        raise ValueError(
            f"host {host!r} is not localhost, so other machines could run every "
            "tool; pass allow_remote=True (serve --http --allow-remote) to do this "
            "on purpose"
        )
    root: Path | None = None
    if multi_repo:
        if repo_root:
            raise ValueError(
                "multi_repo serves the repositories in the registry and takes no repo_root"
            )
        if auto_watch:
            raise ValueError(
                "multi_repo cannot auto-watch; the daemon "
                "(code-review-graph daemon) watches several repositories"
            )
        if os.environ.get("CRG_DATA_DIR", "").strip():
            raise ValueError(
                "multi_repo cannot be combined with CRG_DATA_DIR, which would put "
                "every repository's graph in one database; use per-repository "
                "Registry data_dir entries instead"
            )
        _default_repo_root = None
        if not Registry().list_repos():
            logger.warning(
                "No repositories are registered, so every call will be refused "
                "until one is: code-review-graph register <path>"
            )
    else:
        root = Path(repo_root) if repo_root else find_project_root()
        _default_repo_root = str(root)
    _apply_tool_filter(tools)

    from .tools._common import release_repo_root, trust_repo_root

    # ``serve --repo`` names the root on purpose, so it may be any folder,
    # the home folder included. A root the server only found from its working
    # folder, and any root a tool call sends, is checked as usual. So is the
    # ``--repo`` a multi-worktree router found that way for its child.
    named = os.environ.get(SERVE_ROOT_NOT_NAMED_ENV, "").strip() in ("", "0")
    trusted_root = (
        trust_repo_root(repo_root) if repo_root and named and not multi_repo else None
    )
    previous_stdio_state = _incremental._MCP_STDIO_ACTIVE
    previous_http_state = _incremental._MCP_HTTP_ACTIVE
    _incremental._MCP_STDIO_ACTIVE = transport == "stdio"
    _incremental._MCP_HTTP_ACTIVE = transport == "streamable-http"
    previous_instructions = mcp.instructions
    _multi_repo = multi_repo
    if multi_repo:
        mcp.instructions = SERVER_INSTRUCTIONS + MULTI_REPO_INSTRUCTIONS
    watch_store: GraphStore | None = None
    watch_thread: threading.Thread | None = None
    watch_stop = threading.Event()
    try:
        if auto_watch and root is not None:
            from .postprocessing import run_post_processing

            try:
                watch_store = GraphStore(get_db_path(root))
            except DataFolderError as exc:
                # Serve anyway: each tool call reports the same line.
                logger.warning("Auto-watch was not started: %s", exc)
            else:
                watch_thread = start_watch_thread(
                    root, watch_store, daemon=True,
                    on_files_updated=run_post_processing, stop_event=watch_stop,
                )
                if watch_thread is None:
                    logger.warning("Auto-watch was requested but could not be started")

        if sys.platform == "win32":
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            # Pre-warm sentence-transformers on the main thread before fastmcp's
            # event loop starts. Lazy-loading ``torch`` + tokenizers inside an
            # executor worker thread deadlocks ``semantic_search_nodes_tool`` on
            # Windows stdio MCP (DLL init / OpenMP thread-pool registration grabs
            # locks the loop needs). #385 added ``asyncio.to_thread`` to peer
            # tools but cannot fix this case — the dangerous initialization has
            # to happen on the main thread before any worker thread is spawned.
            from .embeddings import prewarm_local_embeddings

            prewarm_local_embeddings()

        if transport == "stdio":
            # Stdio MCP must keep stdout strictly JSON-RPC. FastMCP's banner/update
            # notices corrupt the handshake stream on clients like Codex CLI.
            mcp.run(transport="stdio", show_banner=False)
        elif transport == "streamable-http":
            if host is None or port is None:
                raise ValueError("streamable-http transport requires host and port")
            # Validate Host/Origin on the HTTP endpoint, whatever the bind. Without
            # it a web page the user visits can point a hostname it controls at
            # this server (DNS rebinding) and drive the tools, which read the
            # user's code. Non-browser MCP clients send no Origin and are
            # unaffected; see code_review_graph.http_origin_guard.
            from .http_origin_guard import build_http_middleware

            if remote_bind:
                warning = _remote_bind_warning(
                    host, port, multi_repo=multi_repo, allowed_hosts=extra_names
                )
                print(warning, file=sys.stderr, flush=True)
            elif allow_remote:
                print(_ALLOW_REMOTE_UNUSED_NOTE, file=sys.stderr, flush=True)
            mcp.run(
                transport="streamable-http",
                host=host,
                port=port,
                middleware=build_http_middleware(host, port, allowed_hosts=extra_names),
            )
        else:
            raise ValueError(f"unsupported transport: {transport!r}")
    finally:
        try:
            if watch_thread is not None:
                watch_stop.set()
                # watch() joins its debouncer before returning. A timed join
                # could leave it using the store after close(), so wait until
                # all watcher work has actually finished (#1121).
                watch_thread.join()
            if watch_store is not None:
                watch_store.close()
        finally:
            _incremental._MCP_STDIO_ACTIVE = previous_stdio_state
            _incremental._MCP_HTTP_ACTIVE = previous_http_state
            _multi_repo = False
            mcp.instructions = previous_instructions
            release_repo_root(trusted_root)


if __name__ == "__main__":
    main()
