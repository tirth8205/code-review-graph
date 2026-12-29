"""Execution flow detection, tracing, and criticality scoring.

Detects entry points in the codebase (functions with no incoming CALLS edges,
framework-decorated handlers, and conventional name patterns), traces execution
paths via forward BFS through CALLS edges, scores each flow for criticality,
and persists results to the ``flows`` / ``flow_memberships`` tables.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import deque
from pathlib import Path
from typing import Iterable, Optional

from .constants import SECURITY_KEYWORDS as _SECURITY_KEYWORDS
from .graph import FlowAdjacency, GraphNode, GraphStore, _sanitize_name
from .parser import _repo_relative_path, normalize_file_path
from .parser import is_test_file as _is_test_file

logger = logging.getLogger(__name__)

_SQL_BATCH = 450
_LANGUAGES_WITH_TEST_ONLY_ROOTS = frozenset({"ruby", "java", "javascript", "typescript", "tsx"})


def _escape_like_literal(value: str) -> str:
    """Escape ``\\``, ``%``, and ``_`` for use in a SQL LIKE pattern."""
    return (
        value.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def expand_changed_file_paths(
    store: GraphStore,
    changed_files: Iterable[str],
    repo_root: str | Path | None = None,
) -> list[str]:
    """Expand *changed_files* to every path form present in the graph.

    ``git diff --name-only`` yields repo-relative paths, while parsed nodes
    store absolute ``file_path`` values (and tests often use relative paths).
    Matching must accept both without treating ``%`` / ``_`` as wildcards
    (#569). When *repo_root* is provided, only exact absolute/relative
    variants are used — the ``LIKE`` basename fallback is skipped so a
    root-level ``util.py`` cannot match ``left/util.py``.
    """
    root = Path(repo_root).resolve() if repo_root is not None else None
    variants: list[str] = []
    seen: set[str] = set()
    relative_inputs: list[str] = []

    def _add(path: str) -> None:
        normalized = normalize_file_path(path)
        if normalized and normalized not in seen:
            seen.add(normalized)
            variants.append(normalized)

    for raw in changed_files:
        text = normalize_file_path(raw)
        _add(text)
        path = Path(raw)
        if path.is_absolute():
            _add(str(path))
            try:
                resolved = path.resolve()
                _add(str(resolved))
                if root is not None:
                    _add(str(resolved.relative_to(root)))
            except (OSError, ValueError):
                pass
        else:
            relative_inputs.append(text)
            if root is not None:
                _add(str(root / path))
                try:
                    _add(str((root / path).resolve()))
                except OSError:
                    pass

    # Exact hits first (graph identities are POSIX-normalized; see #774).
    matched: list[str] = list(variants)
    matched_seen = set(variants)
    if variants:
        for i in range(0, len(variants), _SQL_BATCH):
            path_batch = variants[i:i + _SQL_BATCH]
            placeholders = ",".join("?" * len(path_batch))
            rows = store._conn.execute(
                f"SELECT DISTINCT file_path FROM nodes "  # nosec B608
                f"WHERE file_path IN ({placeholders})",
                path_batch,
            ).fetchall()
            for row in rows:
                fp = row[0]
                if fp not in matched_seen:
                    matched.append(fp)
                    matched_seen.add(fp)

    # LIKE fallback is only for relative inputs without a repo root, where we
    # cannot build exact absolute variants. When repo_root is known, skip it:
    # otherwise root-level ``util.py`` also matches ``left/util.py`` via
    # ``%/util.py``, and incremental clears the wrong file's flows.
    if root is None:
        for rel in relative_inputs:
            escaped = _escape_like_literal(rel)
            patterns = (
                escaped,                 # exact relative path
                f"%/{escaped}",          # POSIX separator anchor
                f"%\\\\{escaped}",       # legacy Windows separator anchor
            )
            for pattern in patterns:
                rows = store._conn.execute(
                    "SELECT DISTINCT file_path FROM nodes "
                    "WHERE file_path LIKE ? ESCAPE '\\'",
                    (pattern,),
                ).fetchall()
                for row in rows:
                    fp = row[0]
                    if fp not in matched_seen:
                        matched.append(fp)
                        matched_seen.add(fp)
    return matched


def _flows_touching_files(
    store: GraphStore,
    file_paths: list[str],
) -> tuple[list[int], list[int], set[str]]:
    """Return ``(node_ids, flow_ids, entry_point_qns)`` for *file_paths*."""
    if not file_paths:
        return [], [], set()

    node_ids = list(store.get_node_ids_by_files(file_paths))
    if not node_ids:
        return [], [], set()

    flow_ids = store.get_flow_ids_by_node_ids(set(node_ids))
    if not flow_ids:
        return node_ids, [], set()

    return node_ids, flow_ids, _flow_node_qns(store, flow_ids)


def _flow_node_qns(store: GraphStore, flow_ids: list[int]) -> set[str]:
    """Return the qualified names of every node in *flow_ids*, entry points included.

    Any of them may head a flow once these flows go: when a caller is deleted or
    stops calling, the next function down has no caller left, so a full rebuild
    traces it even though its own file did not change.
    """
    qns: set[str] = set()
    for i in range(0, len(flow_ids), _SQL_BATCH):
        batch = flow_ids[i:i + _SQL_BATCH]
        placeholders = ",".join("?" * len(batch))
        rows = store._conn.execute(
            f"SELECT n.qualified_name FROM flows f "  # nosec B608
            f"JOIN nodes n ON n.id = f.entry_point_id "
            f"WHERE f.id IN ({placeholders}) "
            f"UNION "
            f"SELECT n.qualified_name FROM flow_memberships fm "
            f"JOIN nodes n ON n.id = fm.node_id "
            f"WHERE fm.flow_id IN ({placeholders})",
            [*batch, *batch],
        ).fetchall()
        qns.update(r[0] for r in rows if r[0])
    return qns


def capture_affected_flow_entry_points(
    store: GraphStore,
    file_paths: list[str],
) -> set[str]:
    """Return the names that may head a flow, for flows touching *file_paths*.

    That is every node of those flows, not only their entry points; see
    :func:`_flow_node_qns`. Must run **before** node replacement: after
    ``remove_file_data`` the old node IDs are gone and membership JOINs can no
    longer find those flows.
    """
    _node_ids, _flow_ids, entry_qns = _flows_touching_files(store, file_paths)
    return entry_qns


def capture_flow_node_ids(store: GraphStore, file_paths: list[str]) -> dict[int, str]:
    """Map the IDs of flow nodes in *file_paths* to their qualified names.

    Must run **before** node replacement, which gives every node a new ID.
    """
    captured: dict[int, str] = {}
    for i in range(0, len(file_paths), _SQL_BATCH):
        batch = file_paths[i:i + _SQL_BATCH]
        placeholders = ",".join("?" * len(batch))
        rows = store._conn.execute(
            f"SELECT id, qualified_name FROM nodes "  # nosec B608
            f"WHERE file_path IN ({placeholders}) AND ("
            f"id IN (SELECT node_id FROM flow_memberships) "
            f"OR id IN (SELECT entry_point_id FROM flows))",
            batch,
        ).fetchall()
        captured.update({row[0]: row[1] for row in rows})
    return captured


def remap_flow_node_ids(store: GraphStore, old_ids: dict[int, str]) -> int:
    """Point stored flows at the new rows of re-parsed nodes (#569).

    ``update --skip-flows``, the path the installed hooks run, never re-traces.
    Deleting the flows of a re-parsed file would lose them until the next full
    post-process, so they stay, keyed to the same symbols by qualified name.
    Nodes that no longer exist are left for :func:`purge_orphan_flow_data`.

    Returns the number of nodes remapped.
    """
    conn = store._conn
    new_ids: dict[int, int] = {}
    for old_id, qualified_name in old_ids.items():
        row = conn.execute(
            "SELECT id FROM nodes WHERE qualified_name = ?", (qualified_name,),
        ).fetchone()
        if row is not None and row[0] != old_id:
            new_ids[old_id] = row[0]
    if not new_ids:
        return 0

    if conn.in_transaction:
        logger.warning("Rolling back uncommitted transaction before BEGIN IMMEDIATE")
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for old_id, new_id in new_ids.items():
            conn.execute(
                "UPDATE flow_memberships SET node_id = ? WHERE node_id = ?",
                (new_id, old_id),
            )
            conn.execute(
                "UPDATE flows SET entry_point_id = ? WHERE entry_point_id = ?",
                (new_id, old_id),
            )
        for flow_id, path_json in conn.execute("SELECT id, path_json FROM flows").fetchall():
            path = json.loads(path_json)
            if any(node_id in new_ids for node_id in path):
                conn.execute(
                    "UPDATE flows SET path_json = ? WHERE id = ?",
                    (json.dumps([new_ids.get(n, n) for n in path]), flow_id),
                )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(new_ids)


def clear_flows_for_files(store: GraphStore, file_paths: list[str]) -> set[str]:
    """Delete flows that touch *file_paths* before those nodes are replaced.

    Returns the qualified names to re-trace after replacement if they are entry
    points then (stable across node ID churn); see :func:`_flow_node_qns`.
    """
    if not file_paths:
        return set()

    node_ids, flow_ids, entry_qns = _flows_touching_files(store, file_paths)
    if not node_ids and not flow_ids:
        return entry_qns

    conn = store._conn
    if conn.in_transaction:
        logger.warning("Rolling back uncommitted transaction before BEGIN IMMEDIATE")
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for i in range(0, len(flow_ids), _SQL_BATCH):
            flow_batch = flow_ids[i:i + _SQL_BATCH]
            placeholders = ",".join("?" * len(flow_batch))
            conn.execute(
                f"DELETE FROM flow_memberships WHERE flow_id IN ({placeholders})",  # nosec B608
                flow_batch,
            )
            conn.execute(
                f"DELETE FROM flows WHERE id IN ({placeholders})",  # nosec B608
                flow_batch,
            )
        # Drop memberships that still point at nodes about to be deleted so
        # replacement cannot leave dangling flow_memberships rows.
        for i in range(0, len(node_ids), _SQL_BATCH):
            node_batch = node_ids[i:i + _SQL_BATCH]
            placeholders = ",".join("?" * len(node_batch))
            conn.execute(
                f"DELETE FROM flow_memberships WHERE node_id IN ({placeholders})",  # nosec B608
                node_batch,
            )
            conn.execute(
                f"DELETE FROM flows WHERE entry_point_id IN ({placeholders})",  # nosec B608
                node_batch,
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return entry_qns


def purge_orphan_flow_data(store: GraphStore) -> int:
    """Remove flow rows/memberships that reference missing nodes.

    Returns the number of orphan memberships deleted.
    """
    conn = store._conn
    if conn.in_transaction:
        logger.warning("Rolling back uncommitted transaction before BEGIN IMMEDIATE")
        conn.rollback()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "DELETE FROM flow_memberships WHERE node_id NOT IN (SELECT id FROM nodes)"
        )
        deleted = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        conn.execute(
            "DELETE FROM flows WHERE entry_point_id NOT IN (SELECT id FROM nodes)"
        )
        # Flows whose memberships were fully purged.
        conn.execute(
            "DELETE FROM flows WHERE id NOT IN ("
            "SELECT DISTINCT flow_id FROM flow_memberships)"
        )
        # No foreign key cascades: a flow dropped above for its missing entry
        # point still has rows for the members that are alive.
        cur = conn.execute(
            "DELETE FROM flow_memberships WHERE flow_id NOT IN (SELECT id FROM flows)"
        )
        deleted += cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return deleted

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Decorator patterns that indicate a function is a framework entry point.
_FRAMEWORK_DECORATOR_PATTERNS: list[re.Pattern[str]] = [
    # Python web frameworks
    re.compile(r"app\.(get|post|put|delete|patch|route|websocket|on_event)", re.IGNORECASE),
    re.compile(r"router\.(get|post|put|delete|patch|route)", re.IGNORECASE),
    re.compile(r"blueprint\.(route|before_request|after_request)", re.IGNORECASE),
    re.compile(r"(before|after)_(request|response)", re.IGNORECASE),
    # CLI frameworks
    re.compile(r"click\.(command|group)", re.IGNORECASE),
    re.compile(r"\w+\.(command|group)\b", re.IGNORECASE),  # Click subgroups: @mygroup.command()
    # Pydantic validators/serializers
    re.compile(r"(field|model)_(serializer|validator)", re.IGNORECASE),
    # Task queues
    re.compile(r"(celery\.)?(task|shared_task|periodic_task)", re.IGNORECASE),
    # Django
    re.compile(r"receiver", re.IGNORECASE),
    re.compile(r"api_view", re.IGNORECASE),
    re.compile(r"\baction\b", re.IGNORECASE),
    # Testing
    re.compile(r"pytest\.(fixture|mark)"),
    # JUnit / TestNG methods are invoked by the runner. The parser keeps an
    # annotation's package and arguments, so both are allowed around the name.
    re.compile(
        r"^(?:[\w.]+\.)?(?:Test|TestFactory|TestTemplate|ParameterizedTest|RepeatedTest"
        r"|BeforeEach|AfterEach|BeforeAll|AfterAll|Before|After|BeforeClass|AfterClass"
        r"|BeforeMethod|AfterMethod|BeforeSuite|AfterSuite|BeforeTest|AfterTest"
        r"|BeforeGroups|AfterGroups|DataProvider)(?:\s*\(.*)?$",
        re.DOTALL,
    ),
    re.compile(r"(override_settings|modify_settings)", re.IGNORECASE),
    # SQLAlchemy / event systems
    re.compile(r"(event\.)?listens_for", re.IGNORECASE),
    # Java Spring
    re.compile(r"(Get|Post|Put|Delete|Patch|RequestMapping)Mapping", re.IGNORECASE),
    re.compile(r"(Scheduled|EventListener|Bean|Configuration)", re.IGNORECASE),
    re.compile(r"KafkaListener", re.IGNORECASE),
    # Temporal Java callbacks are invoked by the workflow runtime.
    re.compile(r"(WorkflowMethod|ActivityMethod)", re.IGNORECASE),
    # JS/TS frameworks
    re.compile(r"(Component|Injectable|Controller|Module|Guard|Pipe)", re.IGNORECASE),
    re.compile(r"(Subscribe|Mutation|Query|Resolver)", re.IGNORECASE),
    # Express / Koa / Hono route handlers
    re.compile(r"(app|router)\.(get|post|put|delete|patch|use|all)\b"),
    # Kotlin coroutines / Android ViewModel
    re.compile(r"(HiltViewModel|AndroidEntryPoint|Inject)", re.IGNORECASE),
    # AI/agent frameworks (pydantic-ai, langchain, etc.)
    re.compile(r"\w+\.(tool|tool_plain|system_prompt|result_validator)\b", re.IGNORECASE),
    re.compile(r"^tool\b"),  # bare @tool (LangChain, etc.)
    # Middleware and exception handlers (Starlette, FastAPI, Sanic)
    re.compile(r"\w+\.(middleware|exception_handler|on_exception)\b", re.IGNORECASE),
    # Generic route decorator (Flask blueprints: @bp.route, @auth_bp.route, etc.)
    re.compile(r"\w+\.route\b", re.IGNORECASE),
]

# An override implements a supertype contract, so its caller is that contract:
# a supertype-typed reference, a framework, or the runtime for Object.hashCode and
# friends. The base is often outside the graph, so no hierarchy walk can rescue it.
# That stops it being dead, but it is no flow root: one with callers is mid-flow.
_OVERRIDE_DECORATOR = re.compile(r"^(?:java\.lang\.)?Override$")

# Name patterns that indicate conventional entry points.
_ENTRY_NAME_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^main$"),
    re.compile(r"^__main__$"),
    re.compile(r"^test_"),
    re.compile(r"^Test[A-Z]"),
    re.compile(r"^on_"),
    re.compile(r"^handle_"),
    # Lambda / serverless handler functions (wired via config, not code calls)
    re.compile(r"^handler$"),
    re.compile(r"^handle$"),
    re.compile(r"^lambda_handler$"),
    # Alembic migration entry points
    re.compile(r"^upgrade$"),
    re.compile(r"^downgrade$"),
    # FastAPI lifecycle / dependency injection
    re.compile(r"^lifespan$"),
    re.compile(r"^get_db$"),
    # Android Activity/Fragment lifecycle
    re.compile(r"^on(Create|Start|Resume|Pause|Stop|Destroy|Bind|Receive)"),
    # Servlet / JAX-RS
    re.compile(r"^do(Get|Post|Put|Delete)$"),
    # Python BaseHTTPRequestHandler
    re.compile(r"^do_(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)$"),
    re.compile(r"^log_message$"),
    # Express middleware signature
    re.compile(r"^(middleware|errorHandler)$"),
    # Angular lifecycle hooks
    re.compile(
        r"^ng(OnInit|OnChanges|OnDestroy|DoCheck"
        r"|AfterContentInit|AfterContentChecked|AfterViewInit|AfterViewChecked)$"
    ),
    # Angular Pipe / ControlValueAccessor / Guards / Resolvers
    re.compile(r"^(transform|writeValue|registerOnChange|registerOnTouched|setDisabledState)$"),
    re.compile(r"^(canActivate|canDeactivate|canActivateChild|canLoad|canMatch|resolve)$"),
    # React class component lifecycle
    re.compile(
        r"^(componentDidMount|componentDidUpdate|componentWillUnmount"
        r"|shouldComponentUpdate|render)$"
    ),
]

# Framework and language conventions that must not pollute other parsers.
_LANGUAGE_ENTRY_NAME_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "php": (
        re.compile(r"^(boot|register)$"),
        re.compile(r"^__invoke$"),
    ),
}


# ---------------------------------------------------------------------------
# Entry-point detection
# ---------------------------------------------------------------------------


def _has_framework_decorator(node: GraphNode) -> bool:
    """Return True if *node* has a decorator matching a framework pattern."""
    decorators = node.extra.get("decorators")
    if not decorators:
        return False
    if isinstance(decorators, str):
        decorators = [decorators]
    for dec in decorators:
        for pat in _FRAMEWORK_DECORATOR_PATTERNS:
            if pat.search(dec):
                return True
    return False


def _has_override_decorator(node: GraphNode) -> bool:
    """Return True if *node* carries Java's ``@Override``."""
    decorators = node.extra.get("decorators")
    if not decorators:
        return False
    if isinstance(decorators, str):
        decorators = [decorators]
    return any(_OVERRIDE_DECORATOR.search(dec) for dec in decorators)


def _matches_entry_name(node: GraphNode) -> bool:
    """Return True if *node*'s name matches a conventional entry-point pattern."""
    for pat in _ENTRY_NAME_PATTERNS:
        if pat.search(node.name):
            return True
    for pat in _LANGUAGE_ENTRY_NAME_PATTERNS.get(node.language, ()):
        if pat.search(node.name):
            return True
    return False


def detect_entry_points(
    store: GraphStore,
    include_tests: bool = False,
) -> list[GraphNode]:
    """Find functions that are entry points in the graph.

    An entry point is a Function/Test node that either:
    1. Has no incoming CALLS edges (true root), or
    2. Has a framework decorator (e.g. ``@app.get``), or
    3. Matches a conventional name pattern (``main``, ``test_*``, etc.).

    When *include_tests* is False (the default), Test nodes are excluded so
    that flow analysis focuses on production entry points.
    """
    # Build a set of all qualified names that are CALLS targets. Exclude
    # edges sourced at File nodes so that script-/notebook-/top-level-only
    # callees (e.g. ``run_job()`` invoked from module scope, a top-level
    # ``<App />`` render) remain detectable as entry points.
    called_qnames = store.get_all_call_targets(include_file_sources=False)

    # Scan all nodes for entry-point candidates.
    candidate_nodes = store.get_nodes_by_kind(["Function", "Test"])

    # A resolved test caller should not hide a production entry point. Ruby
    # and Java test methods and JS/TS test callbacks can be the only indexed
    # callers of a feature that is invoked by a framework at runtime.
    called_outside_tests = (
        store.get_call_targets_outside_tests()
        if any(node.language in _LANGUAGES_WITH_TEST_ONLY_ROOTS for node in candidate_nodes)
        else set()
    )

    entry_points: list[GraphNode] = []
    seen_qn: set[str] = set()

    # Stored file paths are absolute; the root turns them back into project
    # paths so ``tests/`` means the repository's own tests and not a parent
    # directory of the checkout. See :func:`code_review_graph.parser.is_test_file`.
    repo_root = store.get_repo_root()

    for node in candidate_nodes:
        if not include_tests and (
            node.is_test or _is_test_file(node.file_path, repo_root)
        ):
            continue
        if node.extra.get("verilog_kind"):
            continue

        # True root: no one calls this function.
        called = (
            called_outside_tests
            if node.language in _LANGUAGES_WITH_TEST_ONLY_ROOTS
            else called_qnames
        )
        is_entry = (
            node.qualified_name not in called
            or _has_framework_decorator(node)
            or _matches_entry_name(node)
        )

        if is_entry and node.qualified_name not in seen_qn:
            entry_points.append(node)
            seen_qn.add(node.qualified_name)

    return entry_points


# ---------------------------------------------------------------------------
# Flow tracing (BFS)
# ---------------------------------------------------------------------------


def _trace_single_flow(
    adj: FlowAdjacency,
    ep: GraphNode,
    max_depth: int = 15,
) -> Optional[dict]:
    """Trace a single execution flow from *ep* via forward BFS.

    Returns a flow dict (see :func:`trace_flows` for the schema) or ``None``
    if the flow is trivial (single-node, no outgoing CALLS that resolve).
    """
    path_ids: list[int] = [ep.id]
    path_qnames: list[str] = [ep.qualified_name]
    visited: set[str] = {ep.qualified_name}
    queue: deque[tuple[str, int]] = deque([(ep.qualified_name, 0)])

    actual_depth = 0
    nodes_by_qn = adj.nodes_by_qn
    calls_out = adj.calls_out

    while queue:
        current_qn, depth = queue.popleft()
        if depth > actual_depth:
            actual_depth = depth
        if depth >= max_depth:
            continue

        for target_qn in calls_out.get(current_qn, ()):
            if target_qn in visited:
                continue
            target_node = nodes_by_qn.get(target_qn)
            if target_node is None:
                continue
            visited.add(target_qn)
            path_ids.append(target_node.id)
            path_qnames.append(target_qn)
            queue.append((target_qn, depth + 1))

    # Skip trivial single-node flows.
    if len(path_ids) < 2:
        return None

    files = list({
        n.file_path
        for qn in path_qnames
        if (n := nodes_by_qn.get(qn)) is not None
    })

    flow: dict = {
        "name": _sanitize_name(ep.name),
        "entry_point": ep.qualified_name,
        "entry_point_id": ep.id,
        "path": path_ids,
        "depth": actual_depth,
        "node_count": len(path_ids),
        "file_count": len(files),
        "files": files,
        "criticality": 0.0,
    }
    flow["criticality"] = compute_criticality(flow, adj)
    return flow


def trace_flows(
    store: GraphStore,
    max_depth: int = 15,
    include_tests: bool = False,
) -> list[dict]:
    """Trace execution flows from every entry point via forward BFS.

    Returns a list of flow dicts, each containing:
      - name: human-readable flow name (entry point name)
      - entry_point: qualified name of the entry point
      - entry_point_id: node database id of the entry point
      - path: ordered list of node IDs in the flow
      - depth: maximum BFS depth reached
      - node_count: number of distinct nodes in the path
      - file_count: number of distinct files touched
      - files: list of distinct file paths
      - criticality: computed criticality score (0.0-1.0)
    """
    entry_points = detect_entry_points(store, include_tests=include_tests)
    if not entry_points:
        return []

    adj = store.load_flow_adjacency()
    flows: list[dict] = []

    for ep in entry_points:
        flow = _trace_single_flow(adj, ep, max_depth)
        if flow is not None:
            flows.append(flow)

    # Sort by criticality descending.
    flows.sort(key=lambda f: f["criticality"], reverse=True)
    return flows


# ---------------------------------------------------------------------------
# Criticality scoring
# ---------------------------------------------------------------------------


def is_security_sensitive(node: GraphNode, repo_root: Optional[str]) -> bool:
    """Whether *node*'s name or in-repo location mentions a security keyword.

    The qualified name begins with the file's absolute path, so matching it
    whole would read the directories above the checkout too: a repository
    cloned into ``design-system/`` (``sign``) or ``httpx/`` (``http``) would
    flag every symbol. Only the path relative to *repo_root* counts, so an
    ``auth/`` package inside the repository still does. With no known root an
    absolute path cannot be placed, and only the symbol part is used. A File
    node's name is its absolute path, so for a File only the relative path
    counts.
    """
    file_part, sep, symbol = node.qualified_name.partition("::")
    relative = _repo_relative_path(normalize_file_path(file_part), repo_root)
    scoped = f"{relative}{sep}{symbol}" if relative is not None else symbol
    name_lower = "" if node.kind == "File" else node.name.lower()
    scoped_lower = scoped.lower()
    return any(kw in name_lower or kw in scoped_lower for kw in _SECURITY_KEYWORDS)


def compute_criticality(flow: dict, adj: FlowAdjacency) -> float:
    """Score a flow from 0.0 to 1.0 based on multiple weighted factors.

    Weights:
      - File spread:         0.30
      - External calls:      0.20
      - Security sensitivity: 0.25
      - Test coverage gap:   0.15
      - Depth:               0.10
    """
    node_ids: list[int] = flow.get("path", [])
    if not node_ids:
        return 0.0

    nodes_by_id = adj.nodes_by_id
    nodes_by_qn = adj.nodes_by_qn
    calls_out = adj.calls_out
    has_tested_by = adj.has_tested_by

    nodes: list[GraphNode] = [
        n for nid in node_ids if (n := nodes_by_id.get(nid)) is not None
    ]
    if not nodes:
        return 0.0

    # --- File spread (0.0 - 1.0) ---
    file_count = len({n.file_path for n in nodes})
    # Normalize: 1 file => 0.0, 5+ files => 1.0
    file_spread = min((file_count - 1) / 4.0, 1.0) if file_count > 1 else 0.0

    # --- External calls (0.0 - 1.0) ---
    # Calls that target nodes NOT in the graph are considered external.
    external_count = 0
    for n in nodes:
        for target_qn in calls_out.get(n.qualified_name, ()):
            if target_qn not in nodes_by_qn:
                external_count += 1
    # Normalize: 0 => 0.0, 5+ => 1.0
    external_score = min(external_count / 5.0, 1.0)

    # --- Security sensitivity (0.0 - 1.0) ---
    security_hits = sum(1 for n in nodes if is_security_sensitive(n, adj.repo_root))
    security_score = min(security_hits / max(len(nodes), 1), 1.0)

    # --- Test coverage gap (0.0 - 1.0) ---
    tested_count = sum(1 for n in nodes if n.qualified_name in has_tested_by)
    coverage = tested_count / max(len(nodes), 1)
    test_gap = 1.0 - coverage

    # --- Depth (0.0 - 1.0) ---
    depth = flow.get("depth", 0)
    # Normalize: 0 => 0.0, 10+ => 1.0
    depth_score = min(depth / 10.0, 1.0)

    # --- Weighted sum ---
    criticality = (
        file_spread * 0.30
        + external_score * 0.20
        + security_score * 0.25
        + test_gap * 0.15
        + depth_score * 0.10
    )
    return round(min(max(criticality, 0.0), 1.0), 4)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def store_flows(store: GraphStore, flows: list[dict]) -> int:
    """Clear existing flows and persist new ones.

    Returns the number of flows stored.
    """
    # NOTE: store_flows uses _conn directly because it performs
    # multi-statement batch writes (DELETE + INSERT loop) that are
    # tightly coupled to the DB transaction lifecycle.
    conn = store._conn

    if conn.in_transaction:
        logger.warning("Rolling back uncommitted transaction before BEGIN IMMEDIATE")
        conn.rollback()
    # Wrap the full DELETE + INSERT sequence in an explicit transaction
    # so partial writes cannot occur if an exception interrupts the loop.
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM flow_memberships")
        conn.execute("DELETE FROM flows")

        count = 0
        membership_rows: list[tuple[int, int, int]] = []
        for flow in flows:
            node_ids = flow.get("path", [])
            path_json = json.dumps(node_ids)
            cursor = conn.execute(
                """INSERT INTO flows
                   (name, entry_point_id, depth, node_count, file_count,
                    criticality, path_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    flow["name"],
                    flow["entry_point_id"],
                    flow["depth"],
                    flow["node_count"],
                    flow["file_count"],
                    flow["criticality"],
                    path_json,
                ),
            )
            flow_id = cursor.lastrowid
            membership_rows.extend(
                (flow_id, node_id, position)
                for position, node_id in enumerate(node_ids)
            )
            count += 1
        if membership_rows:
            conn.executemany(
                "INSERT OR IGNORE INTO flow_memberships (flow_id, node_id, position) "
                "VALUES (?, ?, ?)",
                membership_rows,
            )

        conn.execute("DELETE FROM metadata WHERE key = 'csharp_flows_dirty'")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return count


def incremental_trace_flows(
    store: GraphStore,
    changed_files: list[str],
    max_depth: int = 15,
    repo_root: str | Path | None = None,
    entry_point_qns: Iterable[str] | None = None,
) -> int:
    """Re-trace only flows that touch *changed_files*.  Much faster than full trace.

    1. Expand *changed_files* to absolute/relative forms present in the graph (#569).
    2. Purge orphan memberships left behind by node ID replacement.
    3. Find flow IDs whose memberships reference nodes in the expanded paths.
    4. Collect entry-point node IDs / qualified names before deleting those flows.
    5. Delete only the affected flows and their memberships.
    6. Re-detect entry points in expanded paths **or** matching the qualified
       names of nodes in those flows (stable across node replacement).
    7. BFS-trace each relevant entry point via :func:`_trace_single_flow`.
    8. INSERT the new flows (without clearing unrelated flows).

    Returns the number of re-traced flows that were stored.
    """
    if store.get_metadata("csharp_flows_dirty") == "1":
        # C# rebinding can change callers and entry points in files that were
        # never reparsed, so a changed-file set cannot bound the work. Retrace
        # in full until the binder reports a complete affected set.
        return store_flows(store, trace_flows(store, max_depth=max_depth))
    if not changed_files and not entry_point_qns:
        return 0

    # Graph identity uses POSIX separators (#774); bridge native-separator
    # caller paths before matching against stored file_path values.
    changed_files = [normalize_file_path(p) for p in changed_files]
    conn = store._conn
    expanded = expand_changed_file_paths(store, changed_files, repo_root=repo_root)
    changed_file_set = set(expanded)
    preserved_entry_qns = {qn for qn in (entry_point_qns or []) if qn}

    # Safety net for callers that replace nodes without clear_flows_for_files.
    purge_orphan_flow_data(store)

    # ------------------------------------------------------------------
    # 1. Find affected flow IDs (path-expanded)
    # ------------------------------------------------------------------
    affected_ids: list[int] = []
    if expanded:
        for i in range(0, len(expanded), _SQL_BATCH):
            path_batch = expanded[i:i + _SQL_BATCH]
            placeholders = ",".join("?" * len(path_batch))
            affected_rows = conn.execute(
                f"SELECT DISTINCT fm.flow_id FROM flow_memberships fm "  # nosec B608
                f"JOIN nodes n ON n.id = fm.node_id "
                f"WHERE n.file_path IN ({placeholders})",
                path_batch,
            ).fetchall()
            affected_ids.extend(r[0] for r in affected_rows)
    preserved_entry_qns |= _flow_node_qns(store, list(dict.fromkeys(affected_ids)))
    # A captured entry point's flow may have lost every row in the changed
    # files (the function it called was renamed). It is re-traced below, so
    # the old row has to go or the flow would be stored twice.
    preserved = sorted(preserved_entry_qns)
    for i in range(0, len(preserved), _SQL_BATCH):
        qn_batch = preserved[i:i + _SQL_BATCH]
        placeholders = ",".join("?" * len(qn_batch))
        affected_rows = conn.execute(
            f"SELECT f.id FROM flows f "  # nosec B608
            f"JOIN nodes n ON n.id = f.entry_point_id "
            f"WHERE n.qualified_name IN ({placeholders})",
            qn_batch,
        ).fetchall()
        affected_ids.extend(r[0] for r in affected_rows)
    affected_ids = list(dict.fromkeys(affected_ids))

    # ------------------------------------------------------------------
    # 2. Collect old entry-point node IDs / QNs before deletion
    # ------------------------------------------------------------------
    entry_point_ids: set[int] = set()
    if affected_ids:
        for i in range(0, len(affected_ids), _SQL_BATCH):
            id_batch = affected_ids[i:i + _SQL_BATCH]
            ep_placeholders = ",".join("?" * len(id_batch))
            ep_rows = conn.execute(
                f"SELECT f.entry_point_id, n.qualified_name FROM flows f "  # nosec B608
                f"LEFT JOIN nodes n ON n.id = f.entry_point_id "
                f"WHERE f.id IN ({ep_placeholders})",
                id_batch,
            ).fetchall()
            for row in ep_rows:
                if row[0] is not None:
                    entry_point_ids.add(row[0])
                if row[1]:
                    preserved_entry_qns.add(row[1])

    # ------------------------------------------------------------------
    # 3. Delete affected flows and their memberships
    # ------------------------------------------------------------------
    # Wrap in an explicit transaction so a crash mid-loop cannot leave
    # orphaned flow_memberships rows pointing at deleted flows.  See #258.
    if affected_ids:
        if conn.in_transaction:
            logger.warning(
                "Rolling back uncommitted transaction before BEGIN IMMEDIATE"
            )
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for fid in affected_ids:
                conn.execute(
                    "DELETE FROM flow_memberships WHERE flow_id = ?", (fid,),
                )
                conn.execute("DELETE FROM flows WHERE id = ?", (fid,))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    # ------------------------------------------------------------------
    # 4. Re-detect entry points and filter to relevant ones
    # ------------------------------------------------------------------
    entry_points = detect_entry_points(store)
    relevant_eps = [
        ep for ep in entry_points
        if (
            ep.file_path in changed_file_set
            or ep.id in entry_point_ids
            or ep.qualified_name in preserved_entry_qns
        )
    ]

    # ------------------------------------------------------------------
    # 5. BFS-trace each relevant entry point
    # ------------------------------------------------------------------
    new_flows: list[dict] = []
    if relevant_eps:
        adj = store.load_flow_adjacency()
        for ep in relevant_eps:
            flow = _trace_single_flow(adj, ep, max_depth)
            if flow is not None:
                new_flows.append(flow)

    # ------------------------------------------------------------------
    # 6. INSERT new flows without clearing unrelated ones
    # ------------------------------------------------------------------
    count = 0
    if new_flows:
        store._begin_immediate()
        try:
            membership_rows: list[tuple[int, int, int]] = []
            for flow in new_flows:
                node_ids = flow.get("path", [])
                path_json = json.dumps(node_ids)
                cursor = conn.execute(
                    """INSERT INTO flows
                       (name, entry_point_id, depth, node_count, file_count,
                        criticality, path_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        flow["name"],
                        flow["entry_point_id"],
                        flow["depth"],
                        flow["node_count"],
                        flow["file_count"],
                        flow["criticality"],
                        path_json,
                    ),
                )
                flow_id = cursor.lastrowid
                membership_rows.extend(
                    (flow_id, node_id, position)
                    for position, node_id in enumerate(node_ids)
                )
                count += 1
            if membership_rows:
                conn.executemany(
                    "INSERT OR IGNORE INTO flow_memberships (flow_id, node_id, position) "
                    "VALUES (?, ?, ?)",
                    membership_rows,
                )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return count


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------


def get_flows(
    store: GraphStore,
    sort_by: str = "criticality",
    limit: int = 50,
) -> list[dict]:
    """Retrieve stored flows from the database.

    Args:
        store: The graph store.
        sort_by: Column to sort by (``criticality``, ``depth``, ``node_count``).
        limit: Maximum number of flows to return.
    """
    allowed_sort = {"criticality", "depth", "node_count", "file_count", "name"}
    if sort_by not in allowed_sort:
        sort_by = "criticality"

    order = "DESC" if sort_by in ("criticality", "depth", "node_count", "file_count") else "ASC"

    # NOTE: get_flows reads from the flows table which is managed by
    # the flows module; _conn access is documented coupling.
    rows = store._conn.execute(
        f"SELECT * FROM flows ORDER BY {sort_by} {order} LIMIT ?",  # nosec B608
        (limit,),
    ).fetchall()

    results: list[dict] = []
    for row in rows:
        results.append({
            "id": row["id"],
            "name": _sanitize_name(row["name"]),
            "entry_point_id": row["entry_point_id"],
            "depth": row["depth"],
            "node_count": row["node_count"],
            "file_count": row["file_count"],
            "criticality": row["criticality"],
            "path": json.loads(row["path_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
    return results


def _flow_details(
    store: GraphStore,
    rows: Iterable[sqlite3.Row],
    step_by_id: dict[int, Optional[dict]],
) -> list[dict]:
    """Build the full flow dict, steps included, for each ``flows`` row.

    *step_by_id* holds the step of every node loaded so far, ``None`` for a
    node that no longer exists. Pass the same dict again to load each node
    only once. Every flow gets its own copies of the steps.
    """
    paths: list[tuple[sqlite3.Row, list[int]]] = [
        (row, json.loads(row["path_json"])) for row in rows
    ]

    missing = {nid for _, path_ids in paths for nid in path_ids if nid not in step_by_id}
    step_by_id.update(dict.fromkeys(missing))
    for node in store.iter_nodes_by_ids(missing):
        step_by_id[node.id] = {
            "node_id": node.id,
            "name": _sanitize_name(node.name),
            "kind": node.kind,
            "file": node.file_path,
            "line_start": node.line_start,
            "line_end": node.line_end,
            "qualified_name": _sanitize_name(node.qualified_name),
        }

    return [
        {
            "id": row["id"],
            "name": _sanitize_name(row["name"]),
            "entry_point_id": row["entry_point_id"],
            "depth": row["depth"],
            "node_count": row["node_count"],
            "file_count": row["file_count"],
            "criticality": row["criticality"],
            "path": path_ids,
            "steps": [step.copy() for nid in path_ids if (step := step_by_id[nid])],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        for row, path_ids in paths
    ]


def get_flow_by_id(store: GraphStore, flow_id: int) -> Optional[dict]:
    """Retrieve a single flow with full path details.

    Returns a dict with the flow metadata plus a ``steps`` list containing
    each node's name, kind, file, and line info.
    """
    # NOTE: get_flow_by_id reads from the flows table; see store_flows note.
    row = store._conn.execute(
        "SELECT * FROM flows WHERE id = ?", (flow_id,)
    ).fetchone()
    if row is None:
        return None
    return _flow_details(store, [row], {})[0]


def get_affected_flows(
    store: GraphStore,
    changed_files: list[str],
) -> dict:
    """Find flows that include nodes from the given changed files.

    Returns::

        {
            "affected_flows": [<flow dicts>],
            "total": <int>,
        }
    """
    if not changed_files:
        return {"affected_flows": [], "total": 0}

    # Find node IDs belonging to changed files.
    node_ids = store.get_node_ids_by_files(changed_files)

    if not node_ids:
        return {"affected_flows": [], "total": 0}

    # Find flow IDs that contain any of these nodes.
    flow_ids = store.get_flow_ids_by_node_ids(node_ids)

    if not flow_ids:
        return {"affected_flows": [], "total": 0}

    affected: list[dict] = []
    step_by_id: dict[int, Optional[dict]] = {}
    for start in range(0, len(flow_ids), _SQL_BATCH):
        batch = flow_ids[start:start + _SQL_BATCH]
        placeholders = ",".join("?" for _ in batch)
        rows = {
            row["id"]: row
            for row in store._conn.execute(  # nosec B608
                f"SELECT * FROM flows WHERE id IN ({placeholders})", batch,
            )
        }
        # Keep the order of flow_ids: the sort below leaves ties in it.
        ordered = [rows[fid] for fid in batch if fid in rows]
        affected.extend(_flow_details(store, ordered, step_by_id))

    # Sort by criticality descending.
    affected.sort(key=lambda f: f.get("criticality", 0), reverse=True)

    return {
        "affected_flows": affected,
        "total": len(affected),
    }
