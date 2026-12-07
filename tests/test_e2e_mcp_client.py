"""End-to-end tests that drive the MCP server with a real MCP client.

Everything else in the suite calls the tool functions in-process. These tests
spawn ``python -m code_review_graph serve`` as a subprocess and talk to it over
stdio with the ``mcp`` client library — the exact transport Claude Code, Cursor,
Codex and Zed use. They therefore cover the parts nothing else does: the CLI
argument wiring, the JSON-RPC handshake, tool registration and schema
generation, JSON serialisation of every tool payload, and error propagation
back to the client.

Portability notes (these run on Linux, macOS and Windows in CI):

* Paths are built with ``pathlib``; comparisons normalise ``\\`` to ``/``.
* The child process gets a copy of ``os.environ`` with ``CRG_HOME`` pointed at
  a temp directory, so the developer's real registry/daemon state is untouched
  and ``list_repos_tool`` is deterministic.
* No ``shell=True`` anywhere; every subprocess takes a list of arguments.
* Text assertions normalise CRLF before matching.
* Every client call and subprocess is bounded by a timeout so a hung server
  fails the test instead of hanging CI.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

try:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from tests.mcp_client_compat import McpError, read_timeout, wire
except ImportError:  # pragma: no cover - ``mcp`` is a hard runtime dependency
    ClientSession = None  # type: ignore[assignment,misc]
    StdioServerParameters = None  # type: ignore[assignment,misc]
    stdio_client = None  # type: ignore[assignment]
    McpError = None  # type: ignore[assignment,misc]
    read_timeout = None  # type: ignore[assignment]
    wire = None  # type: ignore[assignment]

# Generous: a cold interpreter start plus a full tree-sitter build on a loaded
# Windows CI runner is slow, but nothing here should ever take minutes.
CALL_TIMEOUT = 120.0

REPO_SOURCE_ROOT = Path(__file__).resolve().parents[1]

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(ClientSession is None, reason="mcp client library not installed"),
    pytest.mark.skipif(
        shutil.which("git") is None,
        reason="git is required to build the fixture repository",
    ),
]


# ---------------------------------------------------------------------------
# Fixture repository
# ---------------------------------------------------------------------------

CORE_PY = """\
def normalize_amount(value):
    return round(float(value), 2)


def compute_total(items):
    return sum(normalize_amount(item) for item in items)
"""

CORE_PY_MODIFIED = """\
def normalize_amount(value):
    return round(float(value), 2)


def compute_total(items):
    subtotal = sum(normalize_amount(item) for item in items)
    return normalize_amount(subtotal)
"""

SERVICE_PY = """\
from pkg.core import compute_total


def build_invoice(items):
    return {"total": compute_total(items)}
"""

TEST_CORE_PY = """\
from pkg.core import compute_total


def test_compute_total_sums_items():
    assert compute_total([1, 2]) == 3
"""


def _git(repo: Path, *args: str) -> None:
    """Run git in ``repo`` with identity forced on the command line.

    ``-c user.name`` / ``-c user.email`` keep the commit from depending on the
    developer's (or the runner's) global git config, which may be absent.
    """
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=CRG E2E",
            "-c",
            "user.email=e2e@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=CALL_TIMEOUT,
    )


def _make_fixture_repo(root: Path) -> Path:
    """Create a small, real git repository with cross-file calls and a test."""
    repo = root / "sample_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "pkg" / "core.py").write_text(CORE_PY, encoding="utf-8")
    (repo / "pkg" / "service.py").write_text(SERVICE_PY, encoding="utf-8")
    (repo / "tests" / "test_core.py").write_text(TEST_CORE_PY, encoding="utf-8")

    _git(repo.parent, "init", "-q", "-b", "main", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial commit")
    return repo


def _server_env(crg_home: Path) -> dict[str, str]:
    """Environment for the spawned server: isolated state, importable package."""
    env = os.environ.copy()
    # Registry, daemon PID/state and logs all resolve from CRG_HOME.
    env["CRG_HOME"] = str(crg_home)
    # Keep the fixture repo tiny and the build deterministic.
    env["CRG_PARSE_WORKERS"] = "2"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    for key in (
        "CRG_TOOLS",
        "CRG_DATA_DIR",
        "CRG_REPO_ROOT",
        "CRG_PARSE_EXECUTOR",
        "CRG_SERIAL_PARSE",
    ):
        env.pop(key, None)
    # Run the checkout under test, not a version that happens to be installed.
    env["PYTHONPATH"] = os.pathsep.join(
        value for value in (str(REPO_SOURCE_ROOT), env.get("PYTHONPATH")) if value
    )
    return env


def _server_params(
    repo: Path,
    crg_home: Path,
    *,
    multi_worktree: bool = False,
) -> Any:
    """Stdio launch parameters, as an MCP client config file would supply them.

    ``python -m code_review_graph`` is the runnable entry point: ``cli.py`` has
    no ``__main__`` guard, so ``-m code_review_graph.cli`` would exit without
    starting a server. stdio is the default transport (``--http`` opts out), so
    there is no ``--stdio`` flag to pass.
    """
    args = ["-m", "code_review_graph", "serve", "--repo", str(repo)]
    if multi_worktree:
        args.append("--multi-worktree")
    return StdioServerParameters(
        command=sys.executable,
        args=args,
        env=_server_env(crg_home),
        cwd=str(repo),
    )


# ---------------------------------------------------------------------------
# Client helpers
# ---------------------------------------------------------------------------


def _text_blocks(result: Any) -> list[str]:
    return [
        block.text
        for block in result.content
        if getattr(block, "type", None) == "text" and getattr(block, "text", None)
    ]


def _payload(result: Any) -> dict[str, Any]:
    """Decode a successful tool result into the dict the tool returned."""
    assert not wire(result, "isError"), f"tool call failed: {_text_blocks(result)}"
    blocks = _text_blocks(result)
    assert blocks, f"tool returned no text content: {result!r}"
    payload = json.loads(blocks[0])
    assert isinstance(payload, dict), f"expected a JSON object, got {type(payload)!r}"
    return payload


async def _call(session: Any, name: str, arguments: dict[str, Any] | None = None) -> Any:
    return await asyncio.wait_for(
        session.call_tool(name, arguments or {}),
        timeout=CALL_TIMEOUT,
    )


def _posix(path: str) -> str:
    """Normalise a path string so Windows separators compare equal."""
    return path.replace("\\", "/")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_mcp_client_full_review_journey(tmp_path: Path) -> None:
    """Drive the whole review workflow the way a real MCP client would."""
    repo = _make_fixture_repo(tmp_path)
    crg_home = tmp_path / "crg-home"
    crg_home.mkdir()

    async with stdio_client(_server_params(repo, crg_home)) as (read, write):
        async with ClientSession(
            read,
            write,
            read_timeout_seconds=read_timeout(CALL_TIMEOUT),
        ) as session:
            # --- handshake -------------------------------------------------
            init = await asyncio.wait_for(session.initialize(), timeout=CALL_TIMEOUT)
            assert wire(init, "serverInfo").name == "code-review-graph"
            assert init.capabilities.tools is not None

            # --- tool discovery --------------------------------------------
            listed = await asyncio.wait_for(session.list_tools(), timeout=CALL_TIMEOUT)
            names = {tool.name for tool in listed.tools}
            expected = {
                "build_or_update_graph_tool",
                "get_minimal_context_tool",
                "get_impact_radius_tool",
                "query_graph_tool",
                "get_review_context_tool",
                "semantic_search_nodes_tool",
                "detect_changes_tool",
                "get_architecture_overview_tool",
                "refactor_tool",
                "list_repos_tool",
            }
            assert expected <= names, f"missing tools: {sorted(expected - names)}"
            # The server advertises 30 tools; assert the floor, not the exact
            # number, so adding a tool does not break this test.
            assert len(names) >= 30, f"only {len(names)} tools registered"
            build_schema = next(
                tool for tool in listed.tools if tool.name == "build_or_update_graph_tool"
            )
            assert "full_rebuild" in wire(build_schema, "inputSchema")["properties"]

            # --- build ------------------------------------------------------
            built = _payload(
                await _call(
                    session,
                    "build_or_update_graph_tool",
                    {"full_rebuild": True, "repo_root": str(repo)},
                )
            )
            assert built["status"] == "ok"
            assert built["build_type"] == "full"
            assert built["files_parsed"] == 3, built["summary"]
            assert built["total_nodes"] >= 7
            assert built["errors"] == []
            assert (repo / ".code-review-graph" / "graph.db").is_file()

            # --- minimal context (documented first call) --------------------
            context = _payload(
                await _call(
                    session,
                    "get_minimal_context_tool",
                    {"task": "review the invoice change"},
                )
            )
            assert context["status"] == "ok", context
            assert "3 files" in context["summary"], context["summary"]
            assert context["next_tool_suggestions"]

            # --- semantic search -------------------------------------------
            found = _payload(
                await _call(session, "semantic_search_nodes_tool", {"query": "compute_total"})
            )
            assert found["status"] == "ok", found
            hit_names = {row["name"] for row in found["results"]}
            assert "compute_total" in hit_names, hit_names
            assert "test_compute_total_sums_items" in hit_names, hit_names
            compute_total = next(row for row in found["results"] if row["name"] == "compute_total")
            assert compute_total["kind"] == "Function"
            assert _posix(compute_total["file_path"]).endswith("pkg/core.py")
            qualified_name = compute_total["qualified_name"]

            # --- callers_of --------------------------------------------------
            callers = _payload(
                await _call(
                    session,
                    "query_graph_tool",
                    {"pattern": "callers_of", "target": "normalize_amount"},
                )
            )
            assert callers["status"] == "ok", callers
            assert callers["result_count"] == 1, callers["summary"]
            assert [row["name"] for row in callers["results"]] == ["compute_total"]
            assert callers["results"][0]["qualified_name"] == qualified_name
            assert {edge["kind"] for edge in callers["edges"]} == {"CALLS"}

            # A cross-file caller resolves too: service.build_invoice calls
            # core.compute_total through an import.
            cross_file = _payload(
                await _call(
                    session,
                    "query_graph_tool",
                    {"pattern": "callers_of", "target": qualified_name},
                )
            )
            assert cross_file["status"] == "ok", cross_file
            assert "build_invoice" in {row["name"] for row in cross_file["results"]}

            # --- change a file, commit, update, review ----------------------
            (repo / "pkg" / "core.py").write_text(CORE_PY_MODIFIED, encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-q", "-m", "round the invoice subtotal")

            updated = _payload(await _call(session, "build_or_update_graph_tool", {}))
            assert updated["status"] == "ok", updated
            assert updated["build_type"] == "incremental", updated["summary"]

            changes = _payload(await _call(session, "detect_changes_tool", {"base": "HEAD~1"}))
            assert changes["status"] == "ok", changes
            assert [_posix(path) for path in changes["changed_files"]] == ["pkg/core.py"]
            assert changes["changed_file_count"] == 1
            changed_names = {row["name"] for row in changes["changed_functions"]}
            assert "compute_total" in changed_names, changed_names
            assert 0.0 < changes["risk_score"] <= 1.0
            assert changes["review_priorities"], "expected prioritised review items"

            # --- registry ----------------------------------------------------
            repos = _payload(await _call(session, "list_repos_tool", {}))
            assert repos["status"] == "ok", repos
            # CRG_HOME is a fresh temp dir, so the registry must be empty —
            # this is what keeps the test independent of the host machine.
            assert repos["repos"] == [], repos
            assert repos["summary"].startswith("0 registered repository")


@pytest.mark.e2e
def test_shared_postprocess_invalidates_previous_refresh(tmp_path):
    repo = _make_fixture_repo(tmp_path)
    env = {**_server_env(tmp_path / "home"), "CRG_SHARED_DB": str(tmp_path / "shared.db")}

    def run(*args):
        return subprocess.check_output(
            [sys.executable, "-m", "code_review_graph", *args, "--repo", str(repo)],
            env=env, text=True, timeout=30,
        )

    run("build")
    mixed = subprocess.run(
        [sys.executable, "-m", "code_review_graph", "status",
         "--repo", str(repo), "--data-dir", str(tmp_path / "other")],
        env=env, capture_output=True, text=True, timeout=30, check=False,
    )
    assert mixed.returncode == 2
    assert "Select either CRG_SHARED_DB or --data-dir" in mixed.stderr
    run("update")
    assert "Reused the completed refresh" in run("update")
    run("postprocess")
    assert "Reused the completed refresh" not in run("update")
    assert "Reused the completed refresh" in run("update")


@pytest.mark.e2e
def test_shared_cli_reuses_python_facts_but_resolves_imports_locally(tmp_path):
    env = {**_server_env(tmp_path / "home"), "CRG_SHARED_DB": str(tmp_path / "shared.db")}
    importer = (
        "from typing import TYPE_CHECKING\n"
        "from dependency import value\n"
        "if TYPE_CHECKING:\n"
        "    from dependency import Annotation\n"
        "def invoke(argument):\n"
        "    return value(argument)\n"
        "class Outer:\n"
        "    class Service:\n"
        "        def run(self): return invoke(1)\n"
        "class Other:\n"
        "    class Service:\n"
        "        def run(self): return invoke(2)\n"
    )

    def cli(root, *args, **overrides):
        return subprocess.run(
            [sys.executable, "-m", "code_review_graph", *args, "--repo", str(root)],
            env={**env, **overrides}, text=True, capture_output=True, check=True, timeout=60,
        )

    cases = (
        ("left", "dependency.py", "git@github.com:example/crg-facts.git", 0, 8),
        ("right", "dependency/__init__.py", "https://github.com/Example/CRG-Facts", 8, 0),
        ("unrelated", "dependency.py", "https://github.com/example/other", 0, 8),
    )
    for name, dependency, remote, reused, extracted in cases:
        root = tmp_path / name
        root.mkdir()
        _git(root, "init")
        _git(root, "remote", "add", "source", remote)
        (root / "consumer.py").write_text(importer, encoding="utf-8")
        for index in range(6):
            (root / f"filler{index}.py").write_text(
                f"def filler_{index}(): return {index}\n", encoding="utf-8",
            )
        target = root / dependency
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def value(argument): return argument\n", encoding="utf-8")
        _git(root, "add", ".")
        _git(root, "commit", "-qm", "Fixture")
        worker_env = {"CRG_SERIAL_PARSE": "1"} if name == "left" else {
            "CRG_PARSE_EXECUTOR": "process",
        }
        built = cli(root, "build", "--skip-postprocess", **worker_env)
        assert f"Python syntax facts: {reused} reused, {extracted} extracted" in built.stderr
        assert f"Tree-sitter method scopes: {reused} reused, {extracted} extracted" in built.stderr
        summary = json.loads(cli(root, "query", "file_summary", "consumer.py").stdout)
        methods = {row["qualified_name"].split("::", 1)[1] for row in summary["results"]
                   if row["name"] == "run"}
        assert methods == {"Outer.Service.run", "Other.Service.run"}
        imports = json.loads(cli(root, "query", "imports_of", "consumer.py").stdout)
        targets = {_posix(row["import_target"]) for row in imports["results"]}
        assert target.as_posix() in targets
        assert not any(str(tmp_path / peer) in item for peer in ("left", "right", "unrelated")
                       if peer != name for item in targets)


@pytest.mark.e2e
def test_shared_cli_interns_equivalent_input_manifests_across_worktrees(tmp_path):
    repo = _make_fixture_repo(tmp_path)
    source = repo / "pkg" / "service.py"
    source.write_text(SERVICE_PY.replace(
        '    return {"total":', '    """Reconcile aerospace invoices."""\n    return {"total":',
    ) + "\n\ndef invoice_entry(items): return build_invoice(items)\n", encoding="utf-8")
    _git(repo, "add", "pkg/service.py")
    _git(repo, "commit", "-qm", "Document the main entry point")
    sibling = tmp_path / "sibling"
    _git(repo, "worktree", "add", "-q", "-b", "different-branch", str(sibling))
    database = tmp_path / "shared.db"
    env = {**_server_env(tmp_path / "home"), "CRG_SHARED_DB": str(database)}
    os.utime(sibling / "pkg" / "core.py", (42, 42))
    for root in (repo, sibling):
        subprocess.run(
            [sys.executable, "-m", "code_review_graph", "build", "--repo", str(root)],
            env=env, check=True, capture_output=True, timeout=30,
        )
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM crg_graph_inputs").fetchone() == (1,)
        assert db.execute("SELECT COUNT(DISTINCT generation_id) "
                          "FROM crg_generation_bindings").fetchone() == (1,)

    def query(root, *args, environment=env, check=True):
        completed = subprocess.run(
            [sys.executable, "-m", "code_review_graph", "query", *args, "--repo", str(root)],
            env=environment, capture_output=True, check=check, text=True, timeout=30,
        )
        if not check:
            return completed
        result = json.loads(completed.stdout)
        # Local row IDs are not identities across materializations. Compare
        # every returned symbol and relation by its qualified identity.
        for key in ("results", "edges"):
            for row in result[key]:
                row.pop("id", None)
            result[key].sort(key=lambda row: json.dumps(row, sort_keys=True))
        return result

    checks = (("file_summary", "pkg/service.py"), ("imports_of", "pkg/service.py"),
              ("callers_of", "compute_total"))
    before = {args: query(repo, *args) for args in checks}

    def run_tool(*args, environment=env):
        return json.loads(subprocess.check_output(
            [sys.executable, "-m", "code_review_graph", *args, "--repo", str(repo)],
            env=environment, text=True, timeout=30,
        ))

    search = run_tool("search", "aerospace")
    assert search["results"] and search["search_mode"] == "fts"
    assert search["results"][0]["name"] == "build_invoice"
    flows = run_tool("flows")["flows"]
    assert flows
    flow_id = str(flows[0]["id"])

    def steps(environment=env):
        flow = run_tool("flow", "--id", flow_id, environment=environment)["flow"]
        return [(step["qualified_name"], step["file"], step["line_start"])
                for step in flow["steps"]]

    main_steps = steps()
    assert main_steps

    def community_snapshot(environment=env):
        listed = run_tool("communities", environment=environment)
        assert listed["status"] == "ok" and listed["communities"]
        output = {}
        for row in listed["communities"]:
            detail = run_tool("community", "--id", str(row["id"]), "--members",
                              environment=environment)
            assert detail["status"] == "ok"
            community = detail["community"]
            output[row["name"]] = (
                row["size"], row["cohesion"], set(row["members"]),
                {item["qualified_name"] for item in community["member_details"]},
            )
        architecture = run_tool("architecture", environment=environment)
        assert architecture["status"] == "ok"
        refs = {row["id"]: row["name"] for row in architecture["communities"]}
        cross_edges = sorted(
            (refs[edge["source_community"]], refs[edge["target_community"]],
             edge["edge_kind"], edge["source"], edge["target"])
            for edge in architecture["cross_community_edges"]
        )
        return output, architecture["summary"], architecture["warnings"], cross_edges

    original_communities = community_snapshot()
    assert any("build_invoice" in member for row in original_communities[0].values()
               for member in row[2])
    for args, expected in before.items():
        assert query(repo, *args, "--generation-ref", "refs/heads/main") == expected

    _git(repo, "checkout", "-qb", "feature")
    (repo / "pkg" / "service.py").write_text("def only_on_feature(): return 3\n", encoding="utf-8")
    _git(repo, "add", "pkg/service.py")
    _git(repo, "commit", "-qm", "Divergent feature")
    build = [sys.executable, "-m", "code_review_graph", "build", "--repo", str(repo)]
    subprocess.run(build, env=env, check=True, capture_output=True, timeout=30)
    clean = _server_env(tmp_path / "clean-home")
    clean.pop("CRG_SHARED_DB", None)
    subprocess.run(build, env=clean, check=True, capture_output=True, timeout=30)
    for args in checks:
        assert query(repo, *args, "--generation-ref", "refs/heads/feature") == query(
            repo, *args, environment=clean,
        )
    _git(repo, "checkout", "-q", "main")
    subprocess.run(build, env=clean, check=True, capture_output=True, timeout=30)
    retention = subprocess.check_output(
        [sys.executable, "-m", "code_review_graph", "prune", "--apply"],
        env={**env, "CRG_RETENTION_DAYS": "0"}, text=True, timeout=30,
    )
    assert "orphan parser facts -0, orphan manifests -0" in retention
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM crg_graph_inputs").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM crg_graph_input_bindings").fetchone() == (3,)
    historical_search = run_tool("search", "aerospace")
    assert historical_search == search == run_tool("search", "aerospace", environment=clean)
    assert steps() == main_steps == steps(clean)
    assert community_snapshot() == original_communities == community_snapshot(clean)
    assert not run_tool("search", "only_on_feature")["results"]
    for args, expected in before.items():
        assert query(repo, *args, "--generation-ref", "refs/heads/main") == expected
        assert query(repo, *args) == expected
    missing = query(sibling, *checks[0], "--generation-ref", "refs/heads/feature", check=False)
    assert missing.returncode != 0 and "No published graph generation" in missing.stderr


@pytest.mark.e2e
@pytest.mark.parametrize("delta", [False, True])
def test_shared_cli_seeds_only_the_checkout_delta(tmp_path, delta, monkeypatch):
    base = _make_fixture_repo(tmp_path)
    if not delta:
        source = base / "pkg" / "service.py"
        source.write_text(SERVICE_PY.replace(
            '    return {"total":', '    """Reconcile aerospace invoices."""\n    return {"total":',
        ) + "\n\ndef invoice_entry(items): return build_invoice(items)\n", encoding="utf-8")
        _git(base, "add", "pkg/service.py")
        _git(base, "commit", "-qm", "Document the main entry point")
    target = tmp_path / "peer"
    _git(base, "worktree", "add", "-q", "-b", "peer", str(target))
    env = {**_server_env(tmp_path / "home"), "CRG_SHARED_DB": str(tmp_path / "shared.db")}

    def cli(repo, *args):
        return subprocess.check_output(
            [sys.executable, "-m", "code_review_graph", *args, "--repo", str(repo)],
            text=True, env=env, timeout=30,
        )

    cli(base, "build")
    selected = "pkg/service.py"
    if delta:
        _git(target, "mv", selected, "pkg/moved.py")
        _git(target, "rm", "pkg/core.py")
        _git(target, "commit", "-qm", "Move service and remove core")
        selected = "pkg/moved.py"
    seeded = cli(target, "build", "--seed-from", str(base))
    # The renamed source and the unchanged test that imported deleted core.py
    # are re-parsed. The independent files are reused from the seed.
    assert f"re-parsed {2 if delta else 0} files" in seeded
    status = json.loads(cli(target, "status", "--json"))
    assert status["built_at_commit"] == status["current_sha"]
    assert status["built_on_branch"] == "peer"
    results = json.loads(cli(target, "query", "file_summary", selected))["results"]
    assert any(row["name"] == "build_invoice" for row in results)
    assert all(Path(row["file_path"]).is_relative_to(target) for row in results)
    baseline = json.loads(cli(base, "query", "file_summary", "pkg/core.py"))["results"]
    assert any(row["name"] == "compute_total" for row in baseline)
    if delta:
        for previous in ("pkg/core.py", "pkg/service.py"):
            assert not json.loads(cli(target, "query", "file_summary", previous))["results"]
    else:
        from code_review_graph.graph import GraphStore

        database = Path(env["CRG_SHARED_DB"])
        with sqlite3.connect(database) as db:
            assert db.execute(
                "SELECT COUNT(*), COUNT(DISTINCT generation_id) FROM crg_generation_bindings",
            ).fetchone() == (2, 1)
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        with GraphStore(database, checkout=target, read_only=True, view_seed=False) as store:
            assert not store.has_nodes()
        search = json.loads(cli(target, "search", "aerospace"))
        assert search["search_mode"] == "fts"
        assert search["results"][0]["name"] == "build_invoice"
        flows = json.loads(cli(target, "flows"))["flows"]
        steps = json.loads(cli(target, "flow", "--id", str(flows[0]["id"])))["flow"]["steps"]
        assert steps and all(Path(step["file"]).is_relative_to(target) for step in steps)
        communities = json.loads(cli(target, "communities"))["communities"]
        community_id = str(communities[0]["id"])
        detail = json.loads(cli(target, "community", "--id", community_id, "--members"))
        members = [entry["qualified_name"] for entry in detail["community"]["member_details"]]
        assert members and all(Path(name.partition("::")[0]).is_relative_to(target)
                               for name in members)
        with GraphStore(database, checkout=target, read_only=True) as store:
            with store.open_generation(
                "refs/heads/peer", projections=True, require_communities=True,
            ) as snapshot:
                members = [row[0] for row in snapshot._conn.execute(
                    "SELECT qualified_name FROM nodes WHERE community_id IS NOT NULL",
                )]
        assert members and all(Path(name.partition("::")[0]).is_relative_to(target)
                               for name in members)

        source = "pkg/core.py"
        (base / source).write_text("def from_base_only(): return 1\n", encoding="utf-8")
        _git(base, "add", source)
        _git(base, "commit", "-qm", "Advance the original checkout")
        cli(base, "build")
        subprocess.check_call(
            [sys.executable, "-m", "code_review_graph", "prune", "--apply"],
            env={**env, "CRG_RETENTION_DAYS": "0"}, timeout=30,
        )
        historical = json.loads(cli(
            target, "query", "file_summary", source, "--generation-ref", "refs/heads/peer",
        ))["results"]
        assert any(row["name"] == "compute_total" for row in historical)
        assert all(row["name"] != "from_base_only" for row in historical)

        (target / source).write_text("def from_peer_only(): return 2\n", encoding="utf-8")
        cli(target, "update")
        for checkout, own, foreign in (
            (base, "from_base_only", "from_peer_only"),
            (target, "from_peer_only", "from_base_only"),
        ):
            rows = json.loads(cli(checkout, "query", "file_summary", source))["results"]
            names = {row["name"] for row in rows}
            assert own in names and foreign not in names


@pytest.mark.e2e
def test_shared_seed_reads_source_paths_under_advanced_gitlink(tmp_path):
    member = tmp_path / "member"
    member.mkdir()
    _git(member, "init", "-q")
    (member / "api.py").write_text("def before_rollup(): return 1\n", encoding="utf-8")
    _git(member, "add", "api.py")
    _git(member, "commit", "-qm", "Initial member")

    base = _make_fixture_repo(tmp_path)
    _git(base, "-c", "protocol.file.allow=always", "submodule", "add", str(member), "dependency")
    _git(base, "commit", "-qm", "Index member")
    target = tmp_path / "peer"
    _git(base, "worktree", "add", "-q", "-b", "peer", str(target))
    _git(target, "-c", "protocol.file.allow=always", "submodule", "update", "--init")

    env = {
        **_server_env(tmp_path / "home"), "CRG_SHARED_DB": str(tmp_path / "shared.db"),
        "CRG_RECURSE_SUBMODULES": "1",
    }

    def cli(root, *args):
        return subprocess.check_output(
            [sys.executable, "-m", "code_review_graph", *args, "--repo", str(root)],
            text=True, env=env, timeout=30,
        )

    cli(base, "build")
    dependency = target / "dependency"
    (dependency / "api.py").write_text("def after_rollup(): return 2\n", encoding="utf-8")
    _git(dependency, "add", "api.py")
    _git(dependency, "commit", "-qm", "Update member API")
    _git(target, "add", "dependency")
    _git(target, "commit", "-qm", "Advance gitlink")
    assert "re-parsed 1 files" in cli(target, "build", "--seed-from", str(base))

    def symbols(root):
        return {row["name"] for row in json.loads(
            cli(root, "query", "file_summary", "dependency/api.py"),
        )["results"] if row["kind"] == "Function"}

    assert symbols(base) == {"before_rollup"}
    assert symbols(target) == {"after_rollup"}


@pytest.mark.e2e
def test_manifest_readiness_accepts_existing_and_newly_published_namespace(tmp_path):
    from code_review_graph.locking import WriteLock

    base = _make_fixture_repo(tmp_path)
    peer = tmp_path / "peer"
    _git(base, "worktree", "add", "-q", "-b", "peer", str(peer))
    env = {**_server_env(tmp_path / "home"), "CRG_SHARED_DB": str(tmp_path / "shared.db")}
    cli = [sys.executable, "-m", "code_review_graph"]
    manifest = tmp_path / "watch.json"
    manifest.write_text(json.dumps({"repos": [{
        "repo": str(base), "data_dir": str(tmp_path / "unused"),
    }]}), encoding="utf-8")

    def ready(root, timeout=20):
        return [*cli, "watch", "--wait-ready", "--repo", str(root), "--timeout", str(timeout)]

    log = tmp_path / "manifest.log"
    with log.open("wb") as output, subprocess.Popen(
        [*cli, "watch", "--manifest", str(manifest)], env=env,
        stdout=output, stderr=subprocess.STDOUT,
    ) as watcher:
        try:
            first = json.loads(subprocess.check_output(ready(base), env=env, timeout=25))
            assert first["branch"] == "main"
            assert first == json.loads(subprocess.check_output(ready(base), env=env, timeout=25))
            with subprocess.Popen(ready(peer), env=env, stdout=subprocess.PIPE) as waiting:
                replacement = manifest.with_suffix(".new")
                replacement.write_text(json.dumps({"repos": [
                    {"repo": str(root), "data_dir": str(tmp_path / "unused")}
                    for root in (base, peer)
                ]}), encoding="utf-8")
                replacement.replace(manifest)
                stdout, _ = waiting.communicate(timeout=25)
                assert waiting.returncode == 0, log.read_text(encoding="utf-8")
            assert json.loads(stdout)["head"] == first["head"]
            with sqlite3.connect(env["CRG_SHARED_DB"]) as db:
                assert db.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT generation_id) FROM crg_generation_bindings",
                ).fetchone() == (2, 1)

            relative = "pkg/core.py"
            source = peer / relative
            original = source.read_bytes()
            changed = b"def same_head_readiness(): return 1\n"
            for contents, symbol in ((changed, True), (original, False)):
                writer = WriteLock(Path(env["CRG_SHARED_DB"]))
                assert writer.acquire()
                try:
                    source.write_bytes(contents)
                    stale = subprocess.run(
                        ready(peer, timeout=1), env=env, timeout=8,
                        capture_output=True, text=True,
                    )
                    assert stale.returncode != 0
                    assert "did not become ready within 1s" in stale.stderr
                finally:
                    writer.release()
                published = json.loads(subprocess.check_output(ready(peer), env=env, timeout=25))
                assert published["head"] == first["head"]
                query = subprocess.check_output([
                    *cli, "query", "file_summary", relative, "--repo", str(peer),
                ], env=env, timeout=10)
                assert (b"same_head_readiness" in query) is symbol
        finally:
            watcher.terminate()
            watcher.wait(timeout=15)


@pytest.mark.e2e
def test_shared_cli_reuses_watcher_reconciliation(tmp_path):
    repo = _make_fixture_repo(tmp_path)
    env = {**_server_env(tmp_path / "home"), "CRG_SHARED_DB": str(tmp_path / "shared.db")}

    def cli(*args):
        return [sys.executable, "-m", "code_review_graph", *args, "--repo", str(repo)]

    subprocess.check_call(cli("build"), env=env, timeout=30)
    relative = "pkg/view.py"
    (repo / relative).write_text("def reconciled_by_watch(): return 1\n", encoding="utf-8")
    log = tmp_path / "watch.log"
    with log.open("wb") as output, subprocess.Popen(
        cli("watch"), env={**env, "CRG_WATCH_HEALTH_INTERVAL": "1"},
        stdout=output, stderr=subprocess.STDOUT,
    ) as watcher:
        try:
            deadline = time.monotonic() + 30
            while "Watching " not in log.read_text(encoding="utf-8"):
                assert watcher.poll() is None, log.read_text(encoding="utf-8")
                assert time.monotonic() < deadline, log.read_text(encoding="utf-8")
                time.sleep(0.1)
            assert "Reused the completed refresh" in subprocess.check_output(
                cli("update"), env=env, text=True, timeout=30,
            )
            query = json.loads(subprocess.check_output(
                cli("query", "file_summary", relative), env=env, text=True, timeout=30,
            ))
            assert "reconciled_by_watch" in {row["name"] for row in query["results"]}
            (repo / relative).write_text("def published_by_event(): return 2\n", encoding="utf-8")
            while True:
                generation = json.loads(subprocess.check_output(
                    cli("query", "file_summary", relative, "--generation-ref", "refs/heads/main"),
                    env=env, text=True, timeout=30,
                ))
                if "published_by_event" in {row["name"] for row in generation["results"]}:
                    break
                assert watcher.poll() is None and time.monotonic() < deadline
                time.sleep(0.1)
        finally:
            watcher.terminate()
            watcher.wait(timeout=15)


@pytest.mark.e2e
@pytest.mark.parametrize("legacy_version", [1, 2])
def test_shared_cli_migrate_preserves_native_rows_and_publishes_existing_ref(
    tmp_path, legacy_version,
):
    repo = _make_fixture_repo(tmp_path)
    database = tmp_path / "shared.db"
    env = {**_server_env(tmp_path / "home"), "CRG_SHARED_DB": str(database)}

    def run(*args):
        return subprocess.check_output(
            [sys.executable, "-m", "code_review_graph", *args],
            env=env, text=True, timeout=30,
        )

    run("build", "--repo", str(repo))
    before = json.loads(run("query", "imports_of", "pkg/service.py", "--repo", str(repo)))
    with sqlite3.connect(database) as db:
        # Model a dc.2 shared store: retain its native checkout tables.
        tables = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' "
            "AND (name GLOB 'crg_generation_*' OR name='crg_graph_generations')",
        ).fetchall()
        for (table,) in tables:
            db.execute(f"DROP TABLE {table}")
        db.execute("UPDATE _crg_shared SET version=?", (legacy_version,))
    assert f"{legacy_version} to 3; unresolved checkout records: 0" in run("migrate-shared")
    assert "3 to 3; unresolved checkout records: 0" in run("migrate-shared")
    current = json.loads(run("query", "imports_of", "pkg/service.py", "--repo", str(repo)))
    historical = json.loads(run(
        "query", "imports_of", "pkg/service.py", "--generation-ref", "refs/heads/main",
        "--repo", str(repo),
    ))
    assert current == before and current["results"] == historical["results"]
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.e2e
def test_shared_cli_crash_rolls_back_written_rows(tmp_path):
    repo = _make_fixture_repo(tmp_path)
    env = {**_server_env(tmp_path / "home"), "CRG_SERIAL_PARSE": "1",
           "CRG_SHARED_DB": str(tmp_path / "shared.db")}
    cli = [sys.executable, "-m", "code_review_graph"]

    def run(*args):
        return subprocess.check_output(
            [*cli, *args, "--repo", str(repo)], env=env, text=True, timeout=20,
        )

    source = repo / "pkg" / "view.py"
    source.write_text("def previous_symbol(): return 1\n", encoding="utf-8")
    run("build")
    source.write_text("def replacement_symbol(): return 2\n", encoding="utf-8")

    def symbols():
        graph = json.loads(run("query", "file_summary", "pkg/view.py"))
        return {node["name"] for node in graph["results"] if node["kind"] == "Function"}

    def publication():
        with sqlite3.connect(env["CRG_SHARED_DB"]) as db:
            manifests = {row[0] for row in db.execute("SELECT digest FROM crg_graph_inputs")}
            bindings = db.execute(
                "SELECT ref, generation_id FROM crg_generation_bindings",
            ).fetchall()
            generations = db.execute("SELECT COUNT(*) FROM crg_graph_generations").fetchone()[0]
            return manifests, bindings, generations

    previous = publication()
    assert len(previous[0]) == previous[2] == 1
    entered = tmp_path / "entered"
    producer = """
import sys, time
from pathlib import Path
from code_review_graph.build_state import REFRESH_REQUEST_KEY
from code_review_graph.cli import main
from code_review_graph.graph import GraphStore

marker = Path(sys.argv.pop(1))
real_write = GraphStore.set_metadata
def pause(self, key, value):
    result = real_write(self, key, value)
    if key == REFRESH_REQUEST_KEY:
        marker.touch()
        time.sleep(30)
    return result
GraphStore.set_metadata = pause
main()
"""
    with subprocess.Popen(
        [sys.executable, "-c", producer, str(entered),
         "update", "--repo", str(repo)], env=env,
    ) as child:
        try:
            deadline = time.monotonic() + 15
            while not entered.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(.02)
            assert entered.exists()
            assert symbols() == {"previous_symbol"}
            assert publication() == previous
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
    assert symbols() == {"previous_symbol"}
    assert publication() == previous
    run("update")
    assert symbols() == {"replacement_symbol"}
    current = publication()
    assert len(current[0] - previous[0]) == 1
    assert current[1] != previous[1] and current[2] == 2
    gc_env = {**env, "CRG_RETENTION_DAYS": "0"}
    for flags, expected in (((), 2), (("--apply", "--compact"), 1)):
        report = subprocess.check_output(
            [*cli, "prune", *flags], env=gc_env, text=True, timeout=30,
        )
        assert "orphan generations -1" in report
        assert "orphan parser facts -2, orphan manifests -1" in report
        assert publication()[1:] == (current[1], expected)
    assert symbols() == {"replacement_symbol"}
    assert list(tmp_path.rglob("*.db")) == [tmp_path / "shared.db"]


@pytest.mark.parametrize("outcome", ["reused", "crash", "different-profile", "new-edit"])
async def test_cli_and_mcp_complete_a_contended_refresh(tmp_path, outcome):
    repo = _make_fixture_repo(tmp_path)
    crg_home = tmp_path / "refresh-home"
    crg_home.mkdir()
    env = {**_server_env(crg_home), "CRG_SERIAL_PARSE": "1"}
    if outcome == "new-edit":
        env["CRG_SHARED_DB"] = str(tmp_path / "shared.db")
    # Keep the production parser and writer; pause the CLI process after
    # it has taken the kernel lock and started parsing.
    producer = """
import sys, time
from pathlib import Path
from code_review_graph.cli import main
from code_review_graph.parser import CodeParser

entered, resume = map(Path, sys.argv[1:3])
del sys.argv[1:3]
real_parse = CodeParser.parse_bytes
def pause(self, path, source):
    result = real_parse(self, path, source)
    if Path(path).name == "core.py" and not entered.exists():
        entered.touch()
        until = time.monotonic() + 60
        while not resume.exists() and time.monotonic() < until:
            time.sleep(0.02)
        if not resume.exists():
            raise TimeoutError("fixture never resumed the parser")
    return result
CodeParser.parse_bytes = pause
main()
"""
    entered, resume = (tmp_path / name for name in ("entered", "resume"))
    with subprocess.Popen(
        [sys.executable, "-c", producer, str(entered), str(resume),
         "build", "--wait", "--skip-postprocess", "--repo", str(repo)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as child:
        try:
            deadline = time.monotonic() + 60
            while not entered.exists() and child.poll() is None and time.monotonic() < deadline:
                await asyncio.sleep(.02)
            assert entered.exists()
            if outcome == "new-edit":
                status = subprocess.run(
                    [sys.executable, "-m", "code_review_graph", "status", "--json",
                     "--repo", str(repo)],
                    env=env, capture_output=True, text=True, timeout=15, check=False,
                )
                assert status.returncode == 1 and "No committed graph" in status.stderr
            params = _server_params(repo, crg_home)
            params.env = {**env, "TEST_REFRESH_WAITER": str(tmp_path / "waiting")}
            waiter = """
import os
from pathlib import Path
from code_review_graph.cli import main
from code_review_graph.tools import build

previous = build._previous_refresh
def mark(*args):
    result = previous(*args)
    Path(os.environ["TEST_REFRESH_WAITER"]).touch()
    return result
build._previous_refresh = mark
main()
"""
            params.args = ["-c", waiter, *params.args[2:]]
            async with stdio_client(params) as (read, write):
                async with ClientSession(
                    read, write, read_timeout_seconds=read_timeout(CALL_TIMEOUT),
                ) as session:
                    await asyncio.wait_for(session.initialize(), timeout=CALL_TIMEOUT)
                    join = asyncio.create_task(_call(session, "build_or_update_graph_tool", {
                        "full_rebuild": True,
                        "postprocess": "minimal" if outcome == "different-profile" else "none",
                        "wait_for_lock": True,
                    }))
                    deadline = time.monotonic() + 45
                    while not (tmp_path / "waiting").exists():
                        assert not join.done() and child.poll() is None
                        assert time.monotonic() < deadline
                        await asyncio.sleep(.02)
                    if outcome == "crash":
                        child.kill()
                    else:
                        if outcome == "new-edit":
                            (repo / "pkg" / "core.py").write_text(
                                CORE_PY + "\ndef arrived_during_refresh(): return 1\n",
                                encoding="utf-8",
                            )
                        resume.touch()
                    result = _payload(await join)
                    assert result["status"] == "ok", result
                    if outcome == "reused":
                        assert result["refresh_reused"] is True, result
                        assert result["files_parsed"] == 0
                    else:
                        assert "refresh_reused" not in result, result
                        assert result["files_parsed"] > 0
                    query = _payload(await _call(session, "query_graph_tool", {
                        "pattern": "file_summary", "target": "pkg/core.py",
                    }))
                    names = {node["name"] for node in query["results"]}
                    assert "compute_total" in names
                    if outcome == "new-edit":
                        assert "arrived_during_refresh" in names
        finally:
            resume.touch()
            stdout, stderr = child.communicate(timeout=20)
        if outcome != "crash":
            assert child.returncode == 0, stdout + stderr
        else:
            assert child.returncode != 0


async def test_mcp_shared_sqlite_isolates_sibling_worktrees(tmp_path, monkeypatch):
    repo = _make_fixture_repo(tmp_path)
    sibling = tmp_path / "sibling"
    _git(repo, "worktree", "add", "-q", "-b", "sibling", str(sibling))
    db = tmp_path / "shared.db"
    relative_path = "pkg/view.py"
    for root, name in ((repo, "left_symbol"), (sibling, "right_symbol")):
        (root / relative_path).write_text(f"def {name}(): return 1\n", encoding="utf-8")
        _git(root, "add", relative_path)

    monkeypatch.setenv("CRG_SHARED_DB", str(db))
    crg_home = tmp_path / "crg-home"
    crg_home.mkdir()
    async with stdio_client(
        _server_params(repo, crg_home, multi_worktree=True)
    ) as (read, write):
        async with ClientSession(
            read, write, read_timeout_seconds=read_timeout(CALL_TIMEOUT),
        ) as session:
            await asyncio.wait_for(session.initialize(), timeout=CALL_TIMEOUT)

            async def query(root: Path, name: str, excluded: str) -> None:
                result = _payload(await _call(session, "query_graph_tool", {
                    "pattern": "file_summary", "target": relative_path, "repo_root": str(root),
                }))
                assert result["status"] == "ok", result
                assert [row["name"] for row in result["results"]
                        if row["kind"] == "Function"] == [name]
                assert all(_posix(row["file_path"]) == (root / relative_path).as_posix()
                           for row in result["results"])
                ref = "refs/heads/main" if root == repo else "refs/heads/sibling"
                historical = _payload(await _call(session, "query_graph_tool", {
                    "pattern": "file_summary", "target": relative_path, "repo_root": str(root),
                    "generation_ref": ref,
                }))
                assert historical["status"] == "ok", historical
                fields = ("qualified_name", "file_path", "line_start", "line_end")
                assert {tuple(row[key] for key in fields) for row in historical["results"]} == {
                    tuple(row[key] for key in fields) for row in result["results"]
                }
                search = _payload(await _call(session, "semantic_search_nodes_tool", {
                    "query": name, "repo_root": str(root),
                }))
                assert name in {node["name"] for node in search["results"]}, search
                other = _payload(await _call(session, "semantic_search_nodes_tool", {
                    "query": excluded, "repo_root": str(root),
                }))
                assert excluded not in {node["name"] for node in other["results"]}, other

            async def refresh(root: Path, *, full: bool) -> dict:
                result = _payload(await _call(session, "build_or_update_graph_tool", {
                    "full_rebuild": full, "repo_root": str(root), "wait_for_lock": True,
                }))
                assert result["status"] == "ok", result
                return result

            await asyncio.gather(refresh(repo, full=True), refresh(sibling, full=True))
            await query(repo, "left_symbol", "right_symbol")
            await query(sibling, "right_symbol", "left_symbol")
            assert list(tmp_path.rglob("*.db")) == [db]

            source = sibling / relative_path
            source.write_text("def right_wip(): return 42\n", encoding="utf-8")
            await refresh(sibling, full=False)
            await query(sibling, "right_wip", "right_symbol")
            await query(repo, "left_symbol", "right_wip")
            assert list(tmp_path.rglob("*.db")) == [db]

            await asyncio.to_thread(
                subprocess.check_call,
                [sys.executable, "-m", "code_review_graph", "forget", relative_path,
                 "--repo", str(sibling)],
                env=_server_env(crg_home), timeout=30,
            )
            forgotten = _payload(await _call(session, "semantic_search_nodes_tool", {
                "query": "right_wip", "repo_root": str(sibling),
            }))
            assert "right_wip" not in {row["name"] for row in forgotten["results"]}, forgotten
            history = _payload(await _call(session, "query_graph_tool", {
                "pattern": "file_summary", "target": relative_path, "repo_root": str(sibling),
                "generation_ref": "refs/heads/sibling",
            }))
            assert not history["results"]
            await query(repo, "left_symbol", "right_wip")
            assert list(tmp_path.rglob("*.db")) == [db]


async def test_mcp_multi_worktree_routes_parallel_graphs(tmp_path: Path) -> None:
    """One stdio session can build and query separate linked-worktree graphs."""
    repo = _make_fixture_repo(tmp_path)
    worktree = tmp_path / "review_worktree"
    _git(repo, "worktree", "add", "-q", "-b", "review", str(worktree))
    (worktree / "pkg" / "worktree_only.py").write_text(
        "def worktree_only():\n    return 'review'\n",
        encoding="utf-8",
    )
    _git(worktree, "add", "pkg/worktree_only.py")
    _git(worktree, "commit", "-q", "-m", "add worktree-only symbol")
    other_repo = _make_fixture_repo(tmp_path / "other")
    crg_home = tmp_path / "crg-home"
    crg_home.mkdir()

    async with stdio_client(
        _server_params(repo, crg_home, multi_worktree=True)
    ) as (read, write):
        async with ClientSession(
            read,
            write,
            read_timeout_seconds=read_timeout(CALL_TIMEOUT),
        ) as session:
            await asyncio.wait_for(session.initialize(), timeout=CALL_TIMEOUT)

            main_build, worktree_build = await asyncio.gather(
                _call(
                    session,
                    "build_or_update_graph_tool",
                    {
                        "full_rebuild": True,
                        "postprocess": "none",
                        "repo_root": str(repo),
                    },
                ),
                _call(
                    session,
                    "build_or_update_graph_tool",
                    {
                        "full_rebuild": True,
                        "postprocess": "none",
                        "repo_root": str(worktree),
                    },
                ),
            )
            assert _payload(main_build)["status"] == "ok"
            assert _payload(worktree_build)["status"] == "ok"
            assert (repo / ".code-review-graph" / "graph.db").is_file()
            assert (worktree / ".code-review-graph" / "graph.db").is_file()

            main_query, worktree_query = await asyncio.gather(
                _call(
                    session,
                    "query_graph_tool",
                    {
                        "pattern": "file_summary",
                        "target": "pkg/worktree_only.py",
                        "repo_root": str(repo),
                    },
                ),
                _call(
                    session,
                    "query_graph_tool",
                    {
                        "pattern": "file_summary",
                        "target": "pkg/worktree_only.py",
                        "repo_root": str(worktree),
                    },
                ),
            )
            main_payload = _payload(main_query)
            worktree_payload = _payload(worktree_query)
            assert main_payload["result_count"] == 0, main_payload
            assert worktree_payload["status"] == "ok", worktree_payload
            assert "worktree_only" in {
                row["name"] for row in worktree_payload["results"]
            }

            with pytest.raises(McpError, match="linked worktree"):
                await _call(
                    session,
                    "list_graph_stats_tool",
                    {"repo_root": str(other_repo)},
                )


async def test_mcp_client_rejects_repo_root_outside_a_project(tmp_path: Path) -> None:
    """A repo_root that is not a project root is refused, not silently served."""
    repo = _make_fixture_repo(tmp_path)
    crg_home = tmp_path / "crg-home"
    crg_home.mkdir()
    # Exists, readable, and deliberately has no .git / .svn / .code-review-graph.
    outsider = tmp_path / "outside"
    outsider.mkdir()
    (outsider / "secrets.txt").write_text("not yours\n", encoding="utf-8")

    async with stdio_client(_server_params(repo, crg_home)) as (read, write):
        async with ClientSession(
            read,
            write,
            read_timeout_seconds=read_timeout(CALL_TIMEOUT),
        ) as session:
            await asyncio.wait_for(session.initialize(), timeout=CALL_TIMEOUT)

            result = await _call(
                session,
                "query_graph_tool",
                {
                    "pattern": "callers_of",
                    "target": "compute_total",
                    "repo_root": str(outsider),
                },
            )
            assert wire(result, "isError"), f"traversal was not refused: {_text_blocks(result)}"
            message = " ".join(_text_blocks(result))
            assert "repo_root" in message, message
            assert "project root" in message, message


def test_cli_daemon_status_reports_no_daemon(tmp_path: Path) -> None:
    """``daemon status`` runs as a plain subprocess and reports a clean slate."""
    crg_home = tmp_path / "crg-home"
    crg_home.mkdir()

    completed = subprocess.run(
        [sys.executable, "-m", "code_review_graph", "daemon", "status"],
        cwd=str(tmp_path),
        env=_server_env(crg_home),
        capture_output=True,
        text=True,
        timeout=CALL_TIMEOUT,
    )

    assert completed.returncode == 0, completed.stderr
    stdout = completed.stdout.replace("\r\n", "\n")
    daemon_lines = [line for line in stdout.split("\n") if line.startswith("Daemon:")]
    assert daemon_lines, stdout
    assert "not running" in daemon_lines[0], daemon_lines[0]
    assert "No repositories configured." in stdout, stdout
    # The isolated home is what the status came from, not the real one.
    assert _posix(str(crg_home)) in _posix(stdout), stdout
