"""Per-tool token budgets for every registered MCP tool.

Why this file exists
--------------------
The project's core promise is that a graph tool call is cheap: CLAUDE.md
documents "5 tool calls, 800 tokens total" for a task. Issue #849 found
``get_affected_flows`` returning ~247k tokens inside that workflow, and
PR #853 capped that one tool. A sweep of the other 29 found the same class
of bug in ten more places -- ``list_communities`` returned 206k tokens with
*default* arguments, ``get_community`` 134k, ``get_architecture_overview``
625k in standard mode.

This module is the regression guard. It calls every registered tool against
one real, module-scoped fixture graph and asserts the serialized response
stays under a documented per-tool ceiling. Removing a cap, or adding an
unbounded field to a response, makes the matching case fail loudly.

How the numbers are produced
----------------------------
* Responses are serialized the way FastMCP 3.x serializes them:
  ``pydantic_core.to_json(value, fallback=str)`` -- compact JSON, no indent.
* Tokens are counted with tiktoken ``cl100k_base`` when tiktoken is
  importable. tiktoken is not a project dependency, so the documented
  fallback is ``len(serialized) / 4``. The two agree within ~5% on this
  payload shape (measured: 206,858 tiktoken vs 203,131 len/4 on the same
  812KB response), and every ceiling below carries far more headroom than
  that, so the assertions hold under either counter.
* Before counting, the fixture repo's absolute path is swapped for the one
  the Linux CI runner gives it (``_ROOT_STAND_IN``), so a long temp folder
  does not change the count.

Reading the budget table
------------------------
``DEFAULT_BUDGET`` is what the tool costs with only its required arguments
-- the number an agent actually pays in a normal workflow.
``WORST_BUDGET`` is what it costs with every verbosity knob pushed past its
hard ceiling; it proves the ceiling exists and binds.

The fixture graph is deliberately small, so these ceilings are not the
absolute worst case on a large repository. What they pin down is the
*shape* of each response: a cap that gets removed lets the list grow with
the fixture's node count and blows the ceiling immediately.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest

from code_review_graph import changes as changes_mod
from code_review_graph import main as crg_main
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.tools import analysis_tools, community_tools, query, review
from code_review_graph.tools import refactor_tools as refactor_mod

try:  # pragma: no cover - exercised only when tiktoken is installed
    import tiktoken

    _ENCODING = tiktoken.get_encoding("cl100k_base")
except Exception:  # pragma: no cover - the documented default path
    _ENCODING = None


# ---------------------------------------------------------------------------
# Fixture repository
# ---------------------------------------------------------------------------

# Sized so the hard ceilings actually bind: 6 packages x 12 modules x 12
# functions = 864 functions across 78 files, giving communities of ~150
# members, >100 hub candidates and >25 affected flows. That is what lets
# ``test_hard_ceilings_bind`` assert exact truncated lengths rather than
# hoping a cap was applied.
_PACKAGES = 6
_MODULES_PER_PACKAGE = 12
_FUNCS_PER_MODULE = 12


def _write_fixture_repo(root: Path) -> list[str]:
    """Generate a deterministic multi-package Python repo. Returns rel paths."""
    (root / ".code-review-graph").mkdir(parents=True, exist_ok=True)
    rel_paths: list[str] = []

    for pkg in range(_PACKAGES):
        pkg_dir = root / f"pkg{pkg}"
        pkg_dir.mkdir(exist_ok=True)
        (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
        rel_paths.append(f"pkg{pkg}/__init__.py")

        for mod in range(_MODULES_PER_PACKAGE):
            lines = [f'"""Module {pkg}.{mod}."""', ""]
            # Import from the neighbouring package so cross-community edges,
            # hub nodes and bridge nodes all have something to find.
            neighbour = (pkg + 1) % _PACKAGES
            lines.append(f"from pkg{neighbour}.mod0 import helper_{neighbour}_0_0")
            lines.append("")
            for fn in range(_FUNCS_PER_MODULE):
                name = f"helper_{pkg}_{mod}_{fn}"
                lines.append(f"def {name}(value):")
                lines.append(f'    """Helper {pkg}.{mod}.{fn}."""')
                # A body long enough for find_large_functions and for the
                # source-snippet budgets to have something to trim.
                for step in range(12):
                    lines.append(f"    value = value + {step}  # step {step}")
                if fn > 0:
                    lines.append(f"    value = helper_{pkg}_{mod}_{fn - 1}(value)")
                lines.append(f"    return helper_{neighbour}_0_0(value)")
                lines.append("")
            path = pkg_dir / f"mod{mod}.py"
            path.write_text("\n".join(lines), encoding="utf-8")
            rel_paths.append(f"pkg{pkg}/mod{mod}.py")

        # One test module per package so flows have entry points and
        # tests_for / test-gap analysis has real data.
        test_lines = [f"from pkg{pkg}.mod0 import *", ""]
        for fn in range(_FUNCS_PER_MODULE):
            test_lines.append(f"def test_helper_{pkg}_0_{fn}():")
            test_lines.append(f"    assert helper_{pkg}_0_{fn}(1) is not None")
            test_lines.append("")
        test_path = pkg_dir / f"test_pkg{pkg}.py"
        test_path.write_text("\n".join(test_lines), encoding="utf-8")
        rel_paths.append(f"pkg{pkg}/test_pkg{pkg}.py")

    return rel_paths


@pytest.fixture(scope="module")
def graph_repo(tmp_path_factory) -> Iterator[dict[str, Any]]:
    """Build the fixture graph exactly once for the whole module."""
    root = tmp_path_factory.mktemp("token-budget-repo")
    rel_paths = _write_fixture_repo(root)

    db_path = root / ".code-review-graph" / "graph.db"
    # Serial parsing keeps the build deterministic and avoids spawning a
    # ProcessPoolExecutor inside the test session. Set for this module only:
    # left in os.environ, it made later tests in the same worker that need a
    # parse pool parse serially instead, and fail.
    with pytest.MonkeyPatch.context() as env:
        env.setenv("CRG_SERIAL_PARSE", "1")
        with GraphStore(db_path) as store:
            full_build(root, store)

        # Populate communities and flows so the tools that read them have data.
        asyncio.run(crg_main.run_postprocess_tool(repo_root=str(root)))
        asyncio.run(crg_main.generate_wiki_tool(repo_root=str(root)))

        yield {
            "root": str(root),
            "files": rel_paths,
            # The last module of the last package: imported by nothing, so a
            # change there is an ordinary change rather than a repo-wide one.
            "leaf_file": f"pkg{_PACKAGES - 1}/mod{_MODULES_PER_PACKAGE - 1}.py",
        }


# ---------------------------------------------------------------------------
# Token accounting
# ---------------------------------------------------------------------------


def _serialize(value: Any) -> str:
    """Serialize a tool result the way the FastMCP layer does."""
    try:
        import pydantic_core

        return pydantic_core.to_json(value, fallback=str).decode()
    except Exception:  # pragma: no cover - pydantic_core ships with fastmcp
        return json.dumps(value, default=str, separators=(",", ":"))


# Most answers carry absolute file paths, so where pytest puts the fixture
# repo changes what a tool seems to cost: the default macOS temp folder under
# /var/folders, or a long --basetemp, adds hundreds of tokens and fails budgets
# that hold on CI. So every answer is measured as if the repo lived at the
# path the Linux CI runner gives it. CI measures exactly what it always did,
# and every other machine measures the same thing.
_ROOT_STAND_IN = "/tmp/pytest-of-runner/pytest-0/token-budget-repo0"


def _root_spellings(root: str) -> list[str]:
    """Every way ``root`` can appear in serialized JSON, longest first.

    Longest first, so the resolved ``/private/var/...`` form on macOS is
    replaced whole rather than leaving ``/private`` in front of the shorter
    ``/var/...`` form.
    """
    path = Path(root)
    forms = {root, str(path.resolve()), path.as_posix(), path.resolve().as_posix()}
    # JSON escapes a path the same way it escapes any string: on Windows,
    # every backslash is doubled.
    encoded = {json.dumps(form, ensure_ascii=False)[1:-1] for form in forms}
    return sorted(encoded, key=len, reverse=True)


def _measured_text(value: Any, root: str) -> str:
    """The serialized response with the fixture root put at the stand-in.

    One pass, so a spelling can never match inside a stand-in it just wrote.
    """
    pattern = "|".join(re.escape(spelling) for spelling in _root_spellings(root))
    return re.sub(pattern, lambda _match: _ROOT_STAND_IN, _serialize(value))


def count_tokens(value: Any, root: str) -> int:
    """Token cost of a serialized tool response.

    Uses tiktoken cl100k_base when available, otherwise the documented
    ``len / 4`` estimate. See the module docstring for why both are safe.
    ``root`` is the fixture repo; see ``_ROOT_STAND_IN``.
    """
    text = _measured_text(value, root)
    if _ENCODING is not None:
        return len(_ENCODING.encode(text, disallowed_special=()))
    return len(text) // 4


# ---------------------------------------------------------------------------
# The budget table
# ---------------------------------------------------------------------------

# A sentinel that pushes any result cap past its hard ceiling.
HUGE = 10**6

# No tool this change owns may exceed this even with every knob maxed out.
# Before the sweep, six tools blew past it by one to two orders of
# magnitude. It is deliberately generous: it is a catastrophe backstop, not
# the workflow budget. The workflow budget is DEFAULT_BUDGET.
ABSOLUTE_MAX_TOKENS = 50_000

# tool name -> (default kwargs, worst-case kwargs, DEFAULT_BUDGET, WORST_BUDGET)
#
# Budgets carry roughly 2x headroom over the measured fixture cost so that
# ordinary parser or fixture drift does not turn this into a flaky test,
# while removing a cap (which multiplies a list by 5-50x) still fails.
BUDGETS: dict[str, dict[str, Any]] = {
    "build_or_update_graph_tool": {
        "default": {"postprocess": "none"},
        "worst": {"postprocess": "none", "detail_level": "standard"},
        "default_max": 1_500,
        # A full build with every part of ``build_summary`` filled is
        # measured on its own repository by
        # ``test_a_full_build_summary_stays_in_the_build_budget``.
        "worst_max": 1_500,
    },
    "run_postprocess_tool": {
        "default": {},
        "worst": {},
        "default_max": 1_500,
        "worst_max": 1_500,
    },
    "get_minimal_context_tool": {
        "default": {},
        "worst": {"task": "review the pull request", "changed_files": "ALL"},
        "default_max": 800,
        "worst_max": 800,
    },
    "get_impact_radius_tool": {
        "default": {"changed_files": "LEAF"},
        "worst": {
            "changed_files": "ALL", "max_depth": 5, "max_results": HUGE,
        },
        "default_max": 12_000,
        # Every list now has a fixed ceiling -- the same 100 nodes / 150
        # edges / 200 files get_review_context applies to the same radius --
        # so a caller asking for everything on a whole-repo diff gets a
        # response whose size is a constant rather than a function of the
        # repository. Before those ceilings this case was 3.4M tokens on this
        # fixture, and DEFAULT arguments cost 189k on kubernetes.
        # Measured here: 43,641 with tiktoken, ~30k under the documented
        # len/4 fallback; the ceiling is the sibling tool's, which carries
        # the same lists at the same caps.
        "worst_max": 50_000,
    },
    "get_impact_radius_tool:compact": {
        "tool": "get_impact_radius_tool",
        "default": {"changed_files": "LEAF", "detail_level": "compact"},
        "worst": {
            "changed_files": "ALL", "max_depth": 5, "max_results": HUGE,
            "detail_level": "compact", "max_files": HUGE,
        },
        # File paths only, each list held to max_files under the 200-file
        # ceiling, and repository-relative, so the cost does not depend on
        # where the checkout lives. Measured 164 and 492 under the len/4
        # fallback; the worst case echoes all 78 changed files. The ceilings
        # leave room for tiktoken, which splits paths finer, and still fail
        # at once if node or edge records come back (the standard response
        # costs tens of thousands here).
        "default_max": 600,
        "worst_max": 2_000,
    },
    # A radius from one symbol. The default is an ordinary function in the leaf
    # module, the symbol-sized twin of the LEAF file above. The worst case is
    # the fixture's most-called helper, five hops out: the same lists and
    # ceilings as a file's radius bound it.
    "get_impact_radius_tool:targets": {
        "tool": "get_impact_radius_tool",
        "default": {
            "targets": [f"helper_{_PACKAGES - 1}_{_MODULES_PER_PACKAGE - 1}_6"],
        },
        "worst": {
            "targets": "CALLEE_TARGETS", "max_depth": 5, "max_results": HUGE,
        },
        # Measured 624 and 22,935 under the len/4 fallback (769 and 29,483
        # with tiktoken).
        "default_max": 3_000,
        "worst_max": 50_000,
    },
    # Names that match no symbol exactly come back as candidates, never as a
    # radius. The worst case sends the most targets allowed, all unclear: the
    # answer lists five of them, ten short candidate rows each.
    "get_impact_radius_tool:unclear_targets": {
        "tool": "get_impact_radius_tool",
        "default": {"targets": ["helper_0_0"]},
        "worst": {"targets": "UNCLEAR_TARGETS", "max_results": HUGE},
        # Measured 498 and 1,955 under the len/4 fallback.
        "default_max": 1_500,
        "worst_max": 4_000,
    },
    "query_graph_tool": {
        # A partial name, so this pins the cost of an ambiguous answer. The
        # full name ``helper_0_0_0`` now resolves to its one symbol.
        "default": {"pattern": "callers_of", "target": "helper_0_0"},
        "worst": {
            "pattern": "file_summary", "target": "pkg0/mod0.py",
            "max_results": HUGE,
        },
        "default_max": 4_000,
        # query.py caps this one via max_results; the ceiling is the caller's
        # own value, so a whole-file summary is the realistic worst case.
        "worst_max": 40_000,
    },
    # The bare target above resolves ambiguously, so it never reaches the
    # callers_of body. This case does, against the fixture's most-called
    # helper: every function in the neighbouring package calls it, so it is
    # the widest call-site list the fixture can produce. It is what pins the
    # cost of returning one row per call site rather than one per caller.
    "query_graph_tool:callers_of": {
        "tool": "query_graph_tool",
        "default": {"pattern": "callers_of", "target": "CALLEE_QN"},
        "worst": {
            "pattern": "callers_of", "target": "CALLEE_QN",
            "max_results": HUGE,
        },
        # Measured 23,599 at the 100-result default and 34,426 for the whole
        # answer. One row per call site costs ~2.7% over one row per caller
        # here: the extra key is a line plus, only where the call is written
        # outside the caller's own file, a path.
        "default_max": 25_000,
        # Bounded only by max_results, like every other query.py pattern, so
        # the caller's own value is the ceiling.
        "worst_max": 40_000,
    },
    # The same widest call-site list, as one "<path>:<line>  <name>" row per
    # call site. Measured 896 (len/4) and 1,707 (tiktoken) at the 100-result
    # default, against 16,948 and 21,646 for the standard rows above, and
    # 1,281 and 2,437 for all 146 call sites. The terse ceiling is 200 rows.
    "query_graph_tool:terse": {
        "tool": "query_graph_tool",
        "default": {"pattern": "callers_of", "target": "CALLEE_QN", "detail_level": "terse"},
        "worst": {
            "pattern": "callers_of", "target": "CALLEE_QN", "detail_level": "terse",
            "max_results": HUGE,
        },
        "default_max": 3_500,
        "worst_max": 5_000,
    },
    # An ambiguous target lists its candidates as rows. Measured 241 and 407;
    # the standard answer to the same call is 3,239 and 3,995.
    "query_graph_tool:terse-ambiguous": {
        "tool": "query_graph_tool",
        "default": {"pattern": "callers_of", "target": "helper_0_0", "detail_level": "terse"},
        "worst": {
            "pattern": "callers_of", "target": "helper_0_0", "detail_level": "terse",
            "max_results": HUGE,
        },
        "default_max": 1_000,
        "worst_max": 1_000,
    },
    "query_graph_tool:path_to-terse": {
        "tool": "query_graph_tool",
        "default": {
            "pattern": "path_to", "target": "helper_0_0_5", "to": "helper_0_0_0",
            "detail_level": "terse",
        },
        "worst": {
            "pattern": "path_to", "target": "helper_0_0_5", "to": "helper_0_0_0",
            "detail_level": "terse", "max_results": HUGE,
        },
        "default_max": 600,
        "worst_max": 600,
    },
    # Callers of callers. Each hop can multiply the rows, so past the first hop
    # the reply is held to query._MAX_CALL_DEPTH_RESULTS rows whatever
    # max_results asks, and depth itself is cut to query._MAX_CALL_DEPTH.
    "query_graph_tool:callers_of_depth": {
        "tool": "query_graph_tool",
        "default": {"pattern": "callers_of", "target": "CALLEE_QN", "depth": 3},
        "worst": {
            "pattern": "callers_of", "target": "CALLEE_QN",
            "depth": HUGE, "max_results": HUGE,
        },
        # Measured 16,965 and 16,980 under the len/4 fallback (21,672 and
        # 21,694 with tiktoken): 100 rows either way, against 778 call sites
        # five hops out. Without the row ceiling the worst case is several
        # times this.
        "default_max": 35_000,
        "worst_max": 35_000,
    },
    "query_graph_tool:callers_of_depth_minimal": {
        "tool": "query_graph_tool",
        "default": {
            "pattern": "callers_of", "target": "CALLEE_QN", "depth": 3,
            "detail_level": "minimal",
        },
        "worst": {
            "pattern": "callers_of", "target": "CALLEE_QN", "depth": HUGE,
            "max_results": HUGE, "detail_level": "minimal",
        },
        # Five rows; measured 332 and 347 under the len/4 fallback.
        "default_max": 2_000,
        "worst_max": 2_000,
    },
    # A route is one answer, so neither max_results nor the minimal cap cuts it.
    # What bounds it is _MAX_ROUTE_HOPS rows. This walks one helper chain across
    # the fixture, the longest route it holds.
    "query_graph_tool:path_to": {
        "tool": "query_graph_tool",
        "default": {
            "pattern": "path_to", "target": "helper_0_0_5", "to": "helper_0_0_0",
        },
        "worst": {
            "pattern": "path_to", "target": "helper_0_0_5", "to": "helper_0_0_0",
            "max_results": HUGE,
        },
        "default_max": 2_000,
        "worst_max": 2_000,
    },
    "get_review_context_tool": {
        "default": {"changed_files": "LEAF"},
        "worst": {
            "changed_files": "ALL", "include_source": True,
            "max_lines_per_file": HUGE, "max_results": HUGE,
            "max_files": HUGE,
        },
        # Larger budgets by design: this is the "give me everything needed to
        # review" tool, and it inlines source. Bounded by max_results
        # (100 nodes / 150 edges), an 800-line shared source budget, and
        # max_lines_per_file capped at 500.
        "default_max": 20_000,
        "worst_max": 50_000,
    },
    "semantic_search_nodes_tool": {
        "default": {"query": "helper"},
        "worst": {"query": "helper", "limit": HUGE},
        "default_max": 8_000,
        # 100 rows, the ceiling in query.py.
        "worst_max": 30_000,
    },
    # One row per hit. Measured 228 and 403 at the default 20 hits, and 882
    # and 1,683 at the 100-row ceiling, which is the standard one.
    "semantic_search_nodes_tool:terse": {
        "tool": "semantic_search_nodes_tool",
        "default": {"query": "helper", "detail_level": "terse"},
        "worst": {"query": "helper", "limit": HUGE, "detail_level": "terse"},
        "default_max": 1_000,
        "worst_max": 3_500,
    },
    "embed_graph_tool": {
        # sentence-transformers is not a test dependency, so this exercises
        # the structured "provider unavailable" error response.
        "default": {},
        "worst": {},
        "default_max": 800,
        "worst_max": 800,
    },
    "list_graph_stats_tool": {
        "default": {},
        "worst": {},
        "default_max": 1_500,
        "worst_max": 1_500,
    },
    "get_docs_section_tool": {
        "default": {"section_name": "usage"},
        "worst": {"section_name": "commands"},
        "default_max": 4_000,
        "worst_max": 4_000,
    },
    "find_large_functions_tool": {
        "default": {},
        "worst": {"min_lines": 1, "limit": HUGE},
        "default_max": 20_000,
        # 100 rows, the ceiling in query.py.
        "worst_max": 30_000,
    },
    # Minimal must stay the cheap way to call this tool, as CLAUDE.md advises.
    "find_large_functions_tool:minimal": {
        "tool": "find_large_functions_tool",
        "default": {"detail_level": "minimal"},
        "worst": {"min_lines": 1, "limit": HUGE, "detail_level": "minimal"},
        "default_max": 4_000,
        "worst_max": 4_000,
    },
    "list_flows_tool": {
        "default": {},
        "worst": {"limit": HUGE},
        "default_max": 12_000,
        "worst_max": 40_000,
    },
    "get_flow_tool": {
        "default": {"flow_id": "FLOW_ID"},
        "worst": {
            "flow_id": "FLOW_ID", "include_source": True,
            "max_steps": HUGE, "max_source_lines": HUGE,
        },
        "default_max": 8_000,
        "worst_max": 40_000,
    },
    "get_affected_flows_tool": {
        "default": {"changed_files": "LEAF"},
        # max_flows=0 is PR #853's documented "no caller limit" escape; it is
        # now still subject to the per-detail-level ceiling.
        "worst": {"changed_files": "ALL", "max_flows": 0},
        "default_max": 6_000,
        # Standard mode carries a full steps list per flow (~980 tokens each
        # on a real repo), so the ceiling is 25 flows rather than PR #853's 50.
        "worst_max": 40_000,
    },
    "list_communities_tool": {
        "default": {},
        "worst": {"max_results": HUGE, "max_members": HUGE},
        "default_max": 12_000,
        "worst_max": 40_000,
    },
    "get_community_tool": {
        "default": {"community_id": "COMMUNITY_ID"},
        "worst": {
            "community_id": "COMMUNITY_ID", "include_members": True,
            "max_members": HUGE,
        },
        "default_max": 3_000,
        "worst_max": 20_000,
    },
    "get_architecture_overview_tool": {
        "default": {},
        "worst": {
            "detail_level": "standard", "max_results": HUGE,
            "max_members": HUGE,
        },
        "default_max": 4_000,
        # Standard mode is the explicit "full per-edge detail" mode: 200
        # cross-community rows plus 25 members per community.
        "worst_max": 50_000,
    },
    "detect_changes_tool": {
        "default": {"changed_files": "LEAF"},
        "worst": {
            "changed_files": "ALL", "include_source": True, "max_depth": 5,
            "max_results": HUGE, "max_flows": HUGE,
        },
        "default_max": 12_000,
        "worst_max": 50_000,
    },
    "refactor_tool:dead_code": {
        "tool": "refactor_tool",
        "default": {"mode": "dead_code"},
        "worst": {"mode": "dead_code", "max_results": HUGE},
        "default_max": 12_000,
        "worst_max": 40_000,
    },
    "refactor_tool:suggest": {
        "tool": "refactor_tool",
        "default": {"mode": "suggest"},
        "worst": {"mode": "suggest", "max_results": HUGE},
        "default_max": 12_000,
        "worst_max": 40_000,
    },
    "refactor_tool:rename": {
        "tool": "refactor_tool",
        "default": {
            "mode": "rename", "old_name": "helper_0_0_0",
            "new_name": "renamed_helper",
        },
        "worst": {
            "mode": "rename", "old_name": "helper_0_0_0",
            "new_name": "renamed_helper", "max_results": HUGE,
        },
        "default_max": 8_000,
        "worst_max": 20_000,
    },
    "apply_refactor_tool": {
        "default": {"refactor_id": "REFACTOR_ID", "dry_run": True},
        "worst": {
            "refactor_id": "REFACTOR_ID", "dry_run": True,
            "max_diff_files": HUGE,
        },
        # A dry-run diff is a bulk artifact by nature -- one unified diff per
        # touched file. It is bounded by max_diff_files (25 by default),
        # never by trimming the individual diffs, so a reviewer always sees
        # a complete diff for each file shown.
        "default_max": 25_000,
        "worst_max": 40_000,
    },
    "generate_wiki_tool": {
        "default": {},
        "worst": {"force": True},
        "default_max": 1_000,
        "worst_max": 1_000,
    },
    "get_wiki_page_tool": {
        "default": {"community_name": "COMMUNITY_NAME"},
        "worst": {"community_name": "COMMUNITY_NAME", "max_chars": HUGE},
        "default_max": 8_000,
        "worst_max": 25_000,
    },
    "get_hub_nodes_tool": {
        "default": {},
        "worst": {"top_n": HUGE},
        "default_max": 4_000,
        "worst_max": 25_000,
    },
    "get_bridge_nodes_tool": {
        "default": {},
        "worst": {"top_n": HUGE},
        "default_max": 4_000,
        "worst_max": 25_000,
    },
    "get_knowledge_gaps_tool": {
        "default": {},
        "worst": {"max_per_category": HUGE},
        "default_max": 8_000,
        "worst_max": 20_000,
    },
    "get_surprising_connections_tool": {
        "default": {},
        "worst": {"top_n": HUGE},
        "default_max": 4_000,
        "worst_max": 30_000,
    },
    "get_suggested_questions_tool": {
        # Bounded by construction: generate_suggested_questions draws at most
        # 3 bridges + 3 hubs + 3 surprises + 2 thin communities + 2 untested
        # hotspots, so it takes no result cap.
        "default": {},
        "worst": {},
        "default_max": 2_000,
        "worst_max": 2_000,
    },
    "traverse_graph_tool": {
        "default": {"query": "helper_0_0_0"},
        "worst": {"query": "helper_0_0_0", "depth": 6, "token_budget": HUGE},
        "default_max": 8_000,
        # The 10,000 ceiling is a chars/4 estimate, which runs low on paths.
        "worst_max": 30_000,
    },
    "list_repos_tool": {
        "no_repo_root": True,
        "default": {},
        "worst": {},
        "default_max": 2_000,
        "worst_max": 2_000,
    },
    "cross_repo_search_tool": {
        "no_repo_root": True,
        # Without a registered repo the tool short-circuits on the empty
        # registry and never reaches the code this budget is meant to bind.
        "needs_registry": True,
        "default": {"query": "helper"},
        "worst": {
            "query": "helper", "limit": HUGE, "max_results": HUGE,
            "repos": "FLOOD_NAMES",
        },
        "default_max": 4_000,
        "worst_max": 30_000,
    },
}


def _pick_row(repo: dict[str, Any], sql: str, column: int) -> Any:
    """Read one id straight from the graph, at call time.

    ``run_postprocess_tool`` is itself under test and rebuilds the flows and
    communities tables with fresh ids, so ids captured once in the fixture
    go stale mid-module.
    """
    with GraphStore(Path(repo["root"]) / ".code-review-graph" / "graph.db") as store:
        rows = store._conn.execute(sql).fetchall()
    return rows[0][column] if rows else None


_FIXTURE_ALIAS = "budget-fixture"


def _register_fixture(repo: dict[str, Any]) -> None:
    """Put the fixture repo in the (temp) registry for the registry tools.

    ``tests/conftest.py`` points ``CRG_HOME`` at an empty directory, so a
    registry tool called from here otherwise returns the "no repositories
    registered" short-circuit and measures none of its own bounds.
    """
    from code_review_graph.registry import Registry

    Registry().register(repo["root"], alias=_FIXTURE_ALIAS)


_FLOW_SQL = "SELECT id FROM flows ORDER BY node_count DESC LIMIT 1"
_COMMUNITY_SQL = "SELECT id, name FROM communities ORDER BY size DESC LIMIT 1"
# The most-called function in the fixture, by incoming CALLS edges. Read from
# the graph rather than hard-coded so it follows the fixture if it changes.
_CALLEE_SQL = (
    "SELECT n.qualified_name FROM nodes n "
    "JOIN edges e ON e.target_qualified = n.qualified_name AND e.kind = 'CALLS' "
    "WHERE n.kind = 'Function' "
    "GROUP BY n.qualified_name ORDER BY COUNT(*) DESC, n.qualified_name LIMIT 1"
)


def _resolve_kwargs(kwargs: dict[str, Any], repo: dict[str, Any]) -> dict[str, Any]:
    """Substitute the fixture-dependent placeholders in a budget entry."""
    resolved: dict[str, Any] = {}
    for key, value in kwargs.items():
        if value == "ALL":
            resolved[key] = repo["files"]
        elif value == "LEAF":
            # A module nothing else imports, so "default" arguments measure a
            # typical change rather than a whole-repo blast radius.
            resolved[key] = [repo["leaf_file"]]
        elif value == "FLOW_ID":
            resolved[key] = _pick_row(repo, _FLOW_SQL, 0)
        elif value == "COMMUNITY_ID":
            resolved[key] = _pick_row(repo, _COMMUNITY_SQL, 0)
        elif value == "COMMUNITY_NAME":
            resolved[key] = _pick_row(repo, _COMMUNITY_SQL, 1)
        elif value == "CALLEE_QN":
            resolved[key] = _pick_row(repo, _CALLEE_SQL, 0)
        elif value == "CALLEE_TARGETS":
            resolved[key] = [_pick_row(repo, _CALLEE_SQL, 0)]
        elif value == "UNCLEAR_TARGETS":
            # Module prefixes such as ``helper_0_1``: no symbol has one as its
            # whole name, so each comes back with its close matches.
            resolved[key] = [
                f"helper_{pkg}_{mod}"
                for pkg in range(_PACKAGES)
                for mod in range(_MODULES_PER_PACKAGE)
            ][:query._MAX_IMPACT_TARGETS]
        elif value == "REFACTOR_ID":
            resolved[key] = repo["refactor_id"]
        elif value == "FLOOD_NAMES":
            # One name that resolves plus a flood that does not: the only
            # caller-supplied list this tool echoes back, so the ceiling has
            # to hold against it, not just against the result set.
            resolved[key] = [_FIXTURE_ALIAS] + ["z" * 200] * 500
        else:
            resolved[key] = value
    return resolved


def _invoke(tool: Any, **kwargs: Any) -> Any:
    """Call a registered MCP tool from a synchronous test.

    Nearly every tool is a coroutine now: the blocking body runs on a worker
    thread so the stdio event loop can still answer other requests (#262).
    Tests care about the payload, not the transport, so drive whichever shape
    the tool has.
    """
    result = tool(**kwargs)
    if inspect.isawaitable(result):
        return asyncio.run(result)
    return result


def _call(name: str, spec: dict[str, Any], kwargs: dict[str, Any],
          repo: dict[str, Any]) -> Any:
    """Invoke one registered tool with fixture-resolved arguments."""
    tool = getattr(crg_main, spec.get("tool", name))
    func = getattr(tool, "fn", tool)
    if spec.get("needs_registry"):
        _register_fixture(repo)
    call_kwargs = _resolve_kwargs(kwargs, repo)
    if not spec.get("no_repo_root"):
        call_kwargs["repo_root"] = repo["root"]
    if inspect.iscoroutinefunction(func):
        return asyncio.run(func(**call_kwargs))
    return func(**call_kwargs)


@pytest.fixture(scope="module")
def repo(graph_repo) -> dict[str, Any]:
    """Fixture graph plus a live refactor_id for apply_refactor_tool."""
    preview = _invoke(
            crg_main.refactor_tool,
        mode="rename", old_name="helper_0_0_0", new_name="renamed_helper",
        repo_root=graph_repo["root"],
    )
    return {**graph_repo, "refactor_id": preview.get("refactor_id", "missing")}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_budget_table_covers_every_registered_tool():
    """Every ``@mcp.tool()`` in main.py must have a budget entry.

    Without this, a new tool could ship unbounded and no case would notice.
    """
    registered = {
        name for name in dir(crg_main)
        if name.endswith("_tool") and callable(getattr(crg_main, name))
        and not name.startswith("_")
    }
    covered = {spec.get("tool", name) for name, spec in BUDGETS.items()}
    assert registered - covered == set(), (
        "MCP tools missing a token budget entry: "
        f"{sorted(registered - covered)}"
    )


@pytest.mark.parametrize("root", [
    "/tmp/r",
    # The macOS default temp folder, then a long --basetemp on top of it.
    "/private/var/folders/8s/_43pf1p154g3q5qr_16lsrx40000gn/T/pytest-of-someone/"
    "pytest-123/token-budget-repo0",
    "/private/var/folders/8s/T/" + "very-long-basetemp-" * 10 + "/token-budget-repo0",
    # A Windows path, which JSON writes with every backslash doubled.
    "C:\\Users\\runneradmin\\AppData\\Local\\Temp\\pytest-0\\token-budget-repo0",
])
def test_measure_does_not_depend_on_where_the_repo_lives(root):
    """The temp folder's path is the machine's cost, not the tool's.

    Most answers carry absolute file paths, so before this the budgets held
    on CI and failed under the default macOS temp folder or a long
    ``--basetemp``.
    """
    sep = "\\" if "\\" in root else "/"

    def answer(at: str) -> dict[str, Any]:
        return {
            "root": at,
            "results": [{"file_path": f"{at}{sep}pkg0{sep}mod{i}.py"} for i in range(50)],
        }

    assert _measured_text(answer(root), root) == _measured_text(
        answer(_ROOT_STAND_IN), _ROOT_STAND_IN,
    )
    assert count_tokens(answer(root), root) == count_tokens(
        answer(_ROOT_STAND_IN), _ROOT_STAND_IN,
    )


@pytest.mark.parametrize("name", sorted(BUDGETS))
def test_default_args_stay_in_budget(name, repo):
    """A tool called the way an agent calls it must be cheap."""
    spec = BUDGETS[name]
    result = _call(name, spec, spec["default"], repo)
    tokens = count_tokens(result, repo["root"])
    assert tokens <= spec["default_max"], (
        f"{name} returned {tokens} tokens with default arguments, over its "
        f"{spec['default_max']} budget. A result cap was probably removed or "
        f"an unbounded field added."
    )


@pytest.mark.parametrize("name", sorted(BUDGETS))
def test_worst_case_args_stay_in_budget(name, repo):
    """Maxing every verbosity knob must still hit a hard ceiling."""
    spec = BUDGETS[name]
    result = _call(name, spec, spec["worst"], repo)
    tokens = count_tokens(result, repo["root"])
    assert tokens <= spec["worst_max"], (
        f"{name} returned {tokens} tokens with maxed arguments, over its "
        f"{spec['worst_max']} ceiling. The hard cap was probably raised or "
        f"removed."
    )
    assert tokens <= ABSOLUTE_MAX_TOKENS, (
        f"{name} returned {tokens} tokens, over the {ABSOLUTE_MAX_TOKENS} "
        "absolute ceiling that no MCP tool response may cross."
    )


def test_caps_actually_bind_on_the_fixture_graph(repo):
    """Guard against a budget that passes only because the fixture is small.

    Each tool below must report ``truncated`` on this fixture at its own
    default arguments. If a cap is removed, the flag disappears and this
    fails even where the raw token count would still squeak under budget.
    """
    root = repo["root"]
    all_files = repo["files"]
    cases = {
        "list_communities": _invoke(
            crg_main.list_communities_tool,
            repo_root=root, max_results=1,
        ),
        "list_flows": _invoke(crg_main.list_flows_tool, repo_root=root, limit=1),
        "get_affected_flows": _invoke(
            crg_main.get_affected_flows_tool,
            repo_root=root, changed_files=all_files, max_flows=1,
        ),
        "refactor_dead_code": _invoke(
            crg_main.refactor_tool,
            repo_root=root, mode="dead_code", max_results=1,
        ),
        "get_hub_nodes": _invoke(crg_main.get_hub_nodes_tool, repo_root=root, top_n=1),
        "get_bridge_nodes": _invoke(
            crg_main.get_bridge_nodes_tool,
            repo_root=root, top_n=1,
        ),
        "get_surprising_connections": _invoke(
            crg_main.get_surprising_connections_tool,
            repo_root=root, top_n=1,
        ),
        "get_architecture_overview": _invoke(
            crg_main.get_architecture_overview_tool,
            repo_root=root, max_results=1,
        ),
    }
    for label, result in cases.items():
        assert result.get("truncated") is True, (
            f"{label} did not report truncation at a cap of 1 -- its result "
            "cap is no longer applied"
        )


# The ceiling constants are themselves part of the contract. Asserting them
# directly is what catches "someone raised the cap" -- a token budget alone
# can be masked by its own headroom, and a length assertion silently passes
# once the ceiling exceeds what the fixture can produce.
MAX_CEILINGS = {
    "community_tools._MAX_MEMBERS": (community_tools._MAX_MEMBERS, 25),
    "community_tools._MAX_COMMUNITIES": (community_tools._MAX_COMMUNITIES, 200),
    "community_tools._MAX_CROSS_EDGES": (community_tools._MAX_CROSS_EDGES, 200),
    "analysis_tools._MAX_HUB_NODES": (analysis_tools._MAX_HUB_NODES, 100),
    "analysis_tools._MAX_BRIDGE_NODES": (analysis_tools._MAX_BRIDGE_NODES, 100),
    "analysis_tools._MAX_SURPRISING": (analysis_tools._MAX_SURPRISING, 100),
    "analysis_tools._MAX_GAPS_PER_CATEGORY": (
        analysis_tools._MAX_GAPS_PER_CATEGORY, 50,
    ),
    "review._MAX_REVIEW_NODES": (review._MAX_REVIEW_NODES, 100),
    "review._MAX_REVIEW_EDGES": (review._MAX_REVIEW_EDGES, 150),
    "review._MAX_REVIEW_SOURCE_LINES": (review._MAX_REVIEW_SOURCE_LINES, 800),
    "review._MAX_LINES_PER_FILE": (review._MAX_LINES_PER_FILE, 500),
    "review._MAX_CHANGED_FUNCTIONS": (review._MAX_CHANGED_FUNCTIONS, 100),
    # Symbols a diff removed, and the users listed for each. Their cost is
    # measured in tests/test_pure_deletion_review.py, which needs a real git
    # history that this fixture does not have.
    "review._MAX_REMOVED_SYMBOLS": (review._MAX_REMOVED_SYMBOLS, 25),
    "changes._MAX_REMOVED_USERS_SHOWN": (changes_mod._MAX_REMOVED_USERS_SHOWN, 3),
    "review._MAX_AFFECTED_FLOWS_STANDARD": (
        review._MAX_AFFECTED_FLOWS_STANDARD, 25,
    ),
    "review._MAX_AFFECTED_FLOWS_MINIMAL": (
        review._MAX_AFFECTED_FLOWS_MINIMAL, 500,
    ),
    "review._MAX_AFFECTED_FLOW_STEPS": (review._MAX_AFFECTED_FLOW_STEPS, 400),
    "refactor_tools._MAX_REFACTOR_RESULTS": (
        refactor_mod._MAX_REFACTOR_RESULTS, 150,
    ),
    "query._MAX_IMPACT_NODES_SHOWN": (query._MAX_IMPACT_NODES_SHOWN, 100),
    "query._MAX_IMPACT_EDGES": (query._MAX_IMPACT_EDGES, 150),
    "query._MAX_IMPACT_FILES": (query._MAX_IMPACT_FILES, 200),
    "query._MAX_SEARCH_RESULTS_STANDARD": (query._MAX_SEARCH_RESULTS_STANDARD, 100),
    "query._MAX_SEARCH_RESULTS_MINIMAL": (query._MAX_SEARCH_RESULTS_MINIMAL, 5),
    "query._MAX_SEARCH_RESULTS_TERSE": (query._MAX_SEARCH_RESULTS_TERSE, 100),
    "query._MAX_TERSE_QUERY_RESULTS": (query._MAX_TERSE_QUERY_RESULTS, 200),
    "query._SEARCH_WINDOW_FACTOR": (query._SEARCH_WINDOW_FACTOR, 3),
    "query._MAX_LARGE_FUNCTIONS_STANDARD": (query._MAX_LARGE_FUNCTIONS_STANDARD, 100),
    "query._MAX_LARGE_FUNCTIONS_MINIMAL": (query._MAX_LARGE_FUNCTIONS_MINIMAL, 25),
    "query._MAX_TRAVERSAL_TOKEN_BUDGET": (query._MAX_TRAVERSAL_TOKEN_BUDGET, 10_000),
    "query._MAX_IMPACT_TARGETS": (query._MAX_IMPACT_TARGETS, 50),
    "query._MAX_UNRESOLVED_TARGETS_SHOWN": (query._MAX_UNRESOLVED_TARGETS_SHOWN, 5),
    "query._MAX_TARGET_CANDIDATES_STANDARD": (query._MAX_TARGET_CANDIDATES_STANDARD, 10),
    "query._MAX_TARGET_CANDIDATES_MINIMAL": (query._MAX_TARGET_CANDIDATES_MINIMAL, 5),
    "query._MAX_CALL_DEPTH": (query._MAX_CALL_DEPTH, 5),
    "query._MAX_CALL_DEPTH_NODES": (query._MAX_CALL_DEPTH_NODES, 1_000),
    "query._MAX_CALL_DEPTH_RESULTS": (query._MAX_CALL_DEPTH_RESULTS, 100),
}


@pytest.mark.parametrize("name", sorted(MAX_CEILINGS))
def test_ceiling_constants_are_not_raised(name):
    """Raising a hard ceiling is a budget change and must be deliberate.

    If a ceiling genuinely needs to grow, update the number here in the same
    commit and say why -- that is the review conversation this test forces.
    """
    actual, allowed = MAX_CEILINGS[name]
    assert actual <= allowed, (
        f"{name} was raised to {actual}, over the {allowed} this budget "
        "table was measured against"
    )


def test_hard_ceilings_bind(repo):
    """A caller asking for everything gets the ceiling, not everything.

    Complements the constant check above: this proves the ceilings are
    actually applied to the response, not merely declared.
    """
    root = repo["root"]
    all_files = repo["files"]

    communities = _invoke(
            crg_main.list_communities_tool,
        repo_root=root, max_members=HUGE,
    )["communities"]
    oversized = [c for c in communities if c["size"] > 25]
    assert oversized, "fixture no longer has a community big enough to cap"
    for community in oversized:
        assert len(community["members"]) == community_tools._MAX_MEMBERS
        assert community["members_truncated"] is True

    hubs = _invoke(crg_main.get_hub_nodes_tool, repo_root=root, top_n=HUGE)
    assert hubs["total"] > analysis_tools._MAX_HUB_NODES
    assert len(hubs["hub_nodes"]) == analysis_tools._MAX_HUB_NODES

    surprises = _invoke(
            crg_main.get_surprising_connections_tool,
        repo_root=root, top_n=HUGE,
    )
    assert len(surprises["surprising_connections"]) == (
        min(surprises["total"], analysis_tools._MAX_SURPRISING)
    )

    flows = _invoke(
            crg_main.get_affected_flows_tool,
        repo_root=root, changed_files=all_files, max_flows=HUGE,
    )
    assert flows["total"] > review._MAX_AFFECTED_FLOWS_STANDARD
    assert len(flows["affected_flows"]) == review._MAX_AFFECTED_FLOWS_STANDARD
    # The shared step budget must also hold, whatever the flow depth.
    emitted = sum(len(f.get("steps") or []) for f in flows["affected_flows"])
    assert emitted <= review._MAX_AFFECTED_FLOW_STEPS

    changes = asyncio.run(crg_main.detect_changes_tool(
        repo_root=root, changed_files=all_files, max_results=HUGE,
    ))
    assert changes["changed_functions_total"] > review._MAX_CHANGED_FUNCTIONS
    assert len(changes["changed_functions"]) == review._MAX_CHANGED_FUNCTIONS

    context = _invoke(
            crg_main.get_review_context_tool,
        repo_root=root, changed_files=all_files, max_results=HUGE,
        max_files=HUGE, include_source=True, max_lines_per_file=HUGE,
    )["context"]
    assert len(context["graph"]["impacted_nodes"]) <= review._MAX_REVIEW_NODES
    assert len(context["graph"]["edges"]) <= review._MAX_REVIEW_EDGES
    emitted_lines = sum(
        len(snippet.splitlines())
        for snippet in context["source_snippets"].values()
    )
    # Each snippet can overshoot by the "..." separators it inserts, so allow
    # a small margin over the raw line budget.
    assert emitted_lines <= review._MAX_REVIEW_SOURCE_LINES * 1.5
    # The source lines themselves are accounted for exactly: the budget is
    # allocated once over the risk-ranked file list, and what a file does not
    # use is handed to the next file rather than spent twice.
    source_lines = sum(
        1
        for snippet in context["source_snippets"].values()
        for line in snippet.splitlines()
        if re.match(r"^\d+: ", line)
    )
    assert source_lines <= review._MAX_REVIEW_SOURCE_LINES
    # And no single file may hold more than its capped share of that budget.
    share_cap = review._source_share_cap(
        review._MAX_REVIEW_SOURCE_LINES, review._MAX_LINES_PER_FILE,
    )
    for name, snippet in context["source_snippets"].items():
        held = sum(
            1 for line in snippet.splitlines() if re.match(r"^\d+: ", line)
        )
        assert held <= share_cap, f"{name} starved the rest of the ranking"

    impact = _invoke(
            crg_main.get_impact_radius_tool,
        repo_root=root, changed_files=all_files, max_depth=5,
        max_results=HUGE,
    )
    assert len(impact["impacted_nodes"]) <= query._MAX_IMPACT_NODES_SHOWN
    assert len(impact["edges"]) <= query._MAX_IMPACT_EDGES
    assert len(impact["changed_nodes"]) <= query._MAX_IMPACT_NODES_SHOWN
    assert len(impact["impacted_files"]) <= query._MAX_IMPACT_FILES
    # Every cap says what it dropped, so the response is never silently short.
    assert impact["nodes_omitted"] == (
        impact["total_impacted"] - len(impact["impacted_nodes"])
    )
    assert impact["changed_nodes_omitted"] > 0
    assert impact["truncated"] is True

    dead = _invoke(
            crg_main.refactor_tool,
        repo_root=root, mode="dead_code", max_results=HUGE,
    )
    assert len(dead["dead_code"]) == min(
        dead["total"], refactor_mod._MAX_REFACTOR_RESULTS,
    )

    search = _invoke(
        crg_main.semantic_search_nodes_tool,
        repo_root=root, query="helper", limit=HUGE,
    )
    assert search["total"] > query._MAX_SEARCH_RESULTS_STANDARD
    assert len(search["results"]) == query._MAX_SEARCH_RESULTS_STANDARD

    large = _invoke(
        crg_main.find_large_functions_tool,
        repo_root=root, min_lines=1, limit=HUGE,
    )
    assert large["total"] > query._MAX_LARGE_FUNCTIONS_STANDARD
    assert len(large["results"]) == query._MAX_LARGE_FUNCTIONS_STANDARD

    traversal = _invoke(
        crg_main.traverse_graph_tool,
        repo_root=root, query="helper_0_0_0", depth=6, token_budget=HUGE,
    )
    assert traversal["token_budget"] == query._MAX_TRAVERSAL_TOKEN_BUDGET
    assert traversal["truncated"] is True


def test_dfs_expands_a_node_reached_again_by_a_shorter_path(tmp_path):
    """A node first reached at the depth limit must not hide what lies past it."""
    root = tmp_path.resolve()
    (root / ".git").mkdir()
    source = root / "graph_shape.py"
    source.write_text(
        "def start_here():\n"
        "    side_a()\n"
        "    side_b()\n"
        "\n"
        "def side_a():\n"
        "    far_leaf()\n"
        "\n"
        "def side_b():\n"
        "    side_c()\n"
        "\n"
        "def side_c():\n"
        "    side_a()\n"
        "\n"
        "def far_leaf():\n"
        "    return 1\n",
        encoding="utf-8",
    )
    store = GraphStore(root / ".code-review-graph" / "graph.db")
    try:
        full_build(root, store)
    finally:
        store.close()

    result = query.traverse_graph_func(
        "start_here", mode="dfs", depth=2, token_budget=10_000, repo_root=str(root),
    )

    names = [entry["name"] for entry in result["traversal"]]
    assert "far_leaf" in names
    assert len(names) == len(set(names))


def _summary_flood_repo(root: Path) -> list[str]:
    """Every part of ``build_summary`` full, at its most costly.

    Twelve kinds of file no parser reads (only three are named), nine Python
    files (only five are named, and nine is few enough for the small-repository
    note). Each Python path is over 256 characters and holds ``[``, so its row
    carries both a ``file`` and an ``ignore_line``, each cut at 256: the
    largest row the summary can hold. Returns the Python paths.
    """
    (root / ".code-review-graph").mkdir(parents=True, exist_ok=True)
    rel_paths = []
    for index in range(9):
        folders = [f"gen-[{index}]"] + ["[x]-long-folder-name-" * 4] * 3
        rel_path = "/".join(folders) + f"/module_with_a_long_name_{index:02d}.py"
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"def f{index}():\n    return {index}\n", encoding="utf-8")
        rel_paths.append(rel_path)
    for ext in (".groovy", ".hs", ".pyi", ".mm", ".fs", ".ml", ".erl", ".clj",
                ".proto", ".cmake", ".nim", ".hx"):
        (root / f"unparsed{ext}").write_text("x\n", encoding="utf-8")
    return rel_paths


@pytest.mark.skipif(os.name == "nt", reason="Windows paths stop at 260 characters")
def test_a_full_build_summary_stays_in_the_build_budget(tmp_path, monkeypatch):
    """``build_summary`` at its fullest still fits the build tool's budget.

    The lists it holds are capped (five files, three extensions) and so is
    each path in them (256 characters), so its size does not grow with the
    repository; ``minimal`` is smaller still.
    """
    from code_review_graph import build_summary

    monkeypatch.setattr(build_summary, "SLOW_FILE_SECONDS", 0.0)
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    root = tmp_path / "token-budget-repo0"
    rel_paths = _summary_flood_repo(root)
    assert all(len(rel_path) > build_summary.MAX_LINE_CHARS for rel_path in rel_paths)
    spec = BUDGETS["build_or_update_graph_tool"]

    standard = _invoke(
        crg_main.build_or_update_graph_tool,
        repo_root=str(root), full_rebuild=True, postprocess="none",
    )
    minimal = _invoke(
        crg_main.build_or_update_graph_tool,
        repo_root=str(root), full_rebuild=True, postprocess="none", detail_level="minimal",
    )

    summary = standard["build_summary"]
    assert len(summary["slow_files"]) == build_summary.MAX_LISTED_FILES
    cap = build_summary.MAX_LINE_CHARS
    for row in summary["slow_files"]:
        # The line is cut between whole escapes, so it can stop a few short.
        assert len(row["file"]) == cap and cap - 4 <= len(row["ignore_line"]) <= cap
    assert len(summary["no_parser"]["by_extension"]) == build_summary.MAX_LISTED_EXTENSIONS
    assert summary["no_parser"]["other"] == 9
    assert summary["small_repo"]["files"] == 9
    standard_tokens = count_tokens(standard, str(root))
    minimal_tokens = count_tokens(minimal, str(root))
    summary_tokens = count_tokens(summary, str(root))
    assert standard_tokens <= spec["worst_max"], (
        f"build_or_update_graph_tool returned {standard_tokens} tokens with a full "
        f"build_summary, over its {spec['worst_max']} ceiling."
    )
    assert minimal_tokens < standard_tokens
    # Five rows of two 256-character strings: about 800 tokens by len / 4 and
    # 1,000 by tiktoken, which splits paths finer.
    assert summary_tokens <= 1_100, f"build_summary alone costs {summary_tokens} tokens"


class TestTruncationContract:
    """The contract PR #853 established, applied to the newly capped tools."""

    def test_list_communities_reports_untruncated_total(self, repo):
        result = _invoke(
            crg_main.list_communities_tool,
            repo_root=repo["root"], max_results=1,
        )
        assert result["status"] == "ok"
        assert result["truncated"] is True
        assert result["total"] > len(result["communities"])
        assert f"showing {len(result['communities'])} of" in result["summary"]

    def test_get_community_keeps_true_size_when_members_cut(self, repo):
        result = _invoke(
            crg_main.get_community_tool,
            repo_root=repo["root"],
            community_id=_pick_row(repo, _COMMUNITY_SQL, 0),
            include_members=True, max_members=1,
        )
        community = result["community"]
        assert community["members_truncated"] is True
        # ``size`` is the real member count, not the truncated list length.
        assert community["size"] > len(community["members"])

    def test_semantic_search_reports_what_it_ranked(self, repo):
        result = _invoke(
            crg_main.semantic_search_nodes_tool,
            repo_root=repo["root"], query="helper", limit=1,
        )
        assert len(result["results"]) == 1
        assert result["truncated"] is True
        assert result["total"] == result["result_count"] == query._SEARCH_WINDOW_FACTOR
        assert result["results_omitted"] == result["total"] - 1
        assert result["total_is_lower_bound"] is True
        assert f"Found {result['total']}+ node(s)" in result["summary"]
        assert f"showing 1 of {result['total']}" in result["summary"]

    def test_semantic_search_counts_exactly_when_the_window_is_not_full(
        self, repo, monkeypatch,
    ):
        # With an embedding model installed, the module's embed_graph_tool case
        # leaves vectors behind, and vector search ranks every node, so the
        # window fills. Count keyword matches only, whatever extras are present.
        from code_review_graph import search as search_mod

        monkeypatch.setattr(search_mod, "_embedding_search", lambda *a, **k: [])
        result = _invoke(
            crg_main.semantic_search_nodes_tool,
            repo_root=repo["root"], query="helper_0_0_0", limit=100,
        )
        assert result["truncated"] is False
        assert result["total"] == len(result["results"]) > 0
        assert result["results_omitted"] == 0
        assert "total_is_lower_bound" not in result
        assert "showing" not in result["summary"]

    @pytest.mark.parametrize(
        ("kwargs", "ranked"),
        [
            ({"limit": 1}, query._SEARCH_WINDOW_FACTOR),
            ({"limit": HUGE}, query._MAX_SEARCH_RESULTS_STANDARD * query._SEARCH_WINDOW_FACTOR),
            (
                {"limit": HUGE, "detail_level": "minimal"},
                query._MAX_SEARCH_RESULTS_MINIMAL * query._SEARCH_WINDOW_FACTOR,
            ),
        ],
    )
    def test_semantic_search_ranks_a_small_multiple_of_what_it_shows(
        self, repo, monkeypatch, kwargs, ranked,
    ):
        asked: list[int] = []
        real = query.hybrid_search

        def spy(*args, **call_kwargs):
            asked.append(call_kwargs["limit"])
            return real(*args, **call_kwargs)

        monkeypatch.setattr(query, "hybrid_search", spy)
        _invoke(
            crg_main.semantic_search_nodes_tool,
            repo_root=repo["root"], query="helper", **kwargs,
        )
        assert asked == [ranked]

    def test_semantic_search_minimal_uses_the_smaller_ceiling(self, repo):
        result = _invoke(
            crg_main.semantic_search_nodes_tool,
            repo_root=repo["root"], query="helper", limit=HUGE,
            detail_level="minimal",
        )
        assert len(result["results"]) == query._MAX_SEARCH_RESULTS_MINIMAL
        assert result["truncated"] is True
        assert result["results_omitted"] == (
            result["total"] - query._MAX_SEARCH_RESULTS_MINIMAL
        )

    def test_large_functions_reports_the_count_before_the_cut(self, repo):
        result = _invoke(
            crg_main.find_large_functions_tool,
            repo_root=repo["root"], min_lines=1, limit=1,
        )
        assert len(result["results"]) == 1
        assert result["truncated"] is True
        assert result["total"] == result["result_count"] == result["total_found"] > 1
        assert result["results_omitted"] == result["total"] - 1
        assert f"showing 1 of {result['total']}" in result["summary"]

    def test_large_functions_fetches_only_what_it_shows(self, repo, monkeypatch):
        asked: list[int] = []
        real = GraphStore.get_nodes_by_size

        def spy(self, *args, **kwargs):
            asked.append(kwargs["limit"])
            return real(self, *args, **kwargs)

        monkeypatch.setattr(GraphStore, "get_nodes_by_size", spy)
        _invoke(
            crg_main.find_large_functions_tool,
            repo_root=repo["root"], min_lines=1, limit=HUGE,
        )
        assert asked == [query._MAX_LARGE_FUNCTIONS_STANDARD]

    def test_large_functions_minimal_costs_less_than_standard(self, repo):
        standard = _invoke(
            crg_main.find_large_functions_tool,
            repo_root=repo["root"], min_lines=1, limit=HUGE,
        )
        minimal = _invoke(
            crg_main.find_large_functions_tool,
            repo_root=repo["root"], min_lines=1, limit=HUGE,
            detail_level="minimal",
        )
        assert count_tokens(minimal, repo["root"]) < count_tokens(standard, repo["root"])
        assert minimal["total"] == standard["total"]
        assert len(minimal["results"]) == query._MAX_LARGE_FUNCTIONS_MINIMAL
        assert set(minimal["results"][0]) <= {
            "name", "kind", "relative_path", "line_start", "line_count",
        }

    @pytest.mark.parametrize("tool, kwargs", [
        (
            "query_graph_tool",
            {"pattern": "callers_of", "target": "CALLEE_QN", "max_results": 5},
        ),
        ("semantic_search_nodes_tool", {"query": "helper", "limit": 5}),
    ])
    def test_terse_costs_less_than_minimal_for_the_same_hits(self, tool, kwargs, repo):
        """Terse is the cheapest way to ask where things are.

        Five hits each way, so the comparison is row for row: minimal caps at
        five, and terse must undercut it there, not only by listing fewer.
        """
        costs = {}
        for level in ("standard", "minimal", "terse"):
            result = _call(tool, {"tool": tool}, {**kwargs, "detail_level": level}, repo)
            assert len(result["results"]) == 5, (level, result)
            costs[level] = count_tokens(result, repo["root"])
        assert costs["terse"] < costs["minimal"] < costs["standard"], costs
        assert costs["terse"] * 2 < costs["minimal"], costs

    def test_terse_query_holds_its_own_ceiling(self, repo, monkeypatch):
        # The fixture's widest answer is under 200 rows, so a lower ceiling
        # proves the cap is applied, and the counts still cover everything.
        monkeypatch.setattr(query, "_MAX_TERSE_QUERY_RESULTS", 7)
        result = _call(
            "query_graph_tool", {"tool": "query_graph_tool"},
            {
                "pattern": "callers_of", "target": "CALLEE_QN",
                "detail_level": "terse", "max_results": HUGE,
            },
            repo,
        )
        assert len(result["results"]) == 7
        assert result["results_omitted"] == result["result_count"] - 7 > 0

    def test_terse_search_uses_its_ceiling(self, repo):
        result = _invoke(
            crg_main.semantic_search_nodes_tool,
            repo_root=repo["root"], query="helper", limit=HUGE, detail_level="terse",
        )
        assert len(result["results"]) == query._MAX_SEARCH_RESULTS_TERSE
        assert result["results_omitted"] == (
            result["result_count"] - query._MAX_SEARCH_RESULTS_TERSE
        ) > 0
        assert all(isinstance(row, str) for row in result["results"])

    def test_traversal_stops_walking_when_the_budget_ends(self, repo, monkeypatch):
        walked: list[str] = []
        real = GraphStore.get_edges_by_source

        def spy(self, qualified_name):
            walked.append(qualified_name)
            return real(self, qualified_name)

        monkeypatch.setattr(GraphStore, "get_edges_by_source", spy)
        result = _invoke(
            crg_main.traverse_graph_tool,
            repo_root=repo["root"], query="helper_0_0_0", depth=6, token_budget=1,
        )
        assert result["traversal"] == []
        assert result["nodes_visited"] == 0
        assert result["truncated"] is True
        assert walked == []

    def test_impact_default_follows_the_environment_setting(self, repo):
        """Through the MCP tool, not just the store: #888's silent 500."""
        script = (
            "import asyncio, json, sys\n"
            "from code_review_graph import main\n"
            "tool = main.get_impact_radius_tool\n"
            "func = getattr(tool, 'fn', tool)\n"
            "result = asyncio.run(func(changed_files=['pkg0/mod0.py'], repo_root=sys.argv[1]))\n"
            "print(json.dumps(len(result['impacted_nodes'])))\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", script, repo["root"]],
            capture_output=True, text=True, timeout=120, check=True,
            env={**os.environ, "CRG_MAX_IMPACT_NODES": "3"},
        )
        assert json.loads(done.stdout.strip().splitlines()[-1]) == 3
        baseline = _invoke(
            crg_main.get_impact_radius_tool,
            repo_root=repo["root"], changed_files=["pkg0/mod0.py"],
        )
        assert len(baseline["impacted_nodes"]) > 3

    def test_detect_changes_flows_carry_no_step_lists(self, repo):
        """#849's payload must not leak back in through detect_changes."""
        result = asyncio.run(crg_main.detect_changes_tool(
            repo_root=repo["root"], changed_files=repo["files"],
        ))

        assert result["status"] == "ok"

        flows = result["affected_flows"]
        assert flows
        assert all("steps" not in flow for flow in flows), (
            "detect_changes embeds per-flow metadata only; full step "
            "lists are what made get_affected_flows return 247k tokens"
        )

    def test_affected_flows_zero_still_hits_the_ceiling(self, repo):
        """``max_flows=0`` means 'no caller limit', not 'no limit'."""
        result = _invoke(
            crg_main.get_affected_flows_tool,
            repo_root=repo["root"], changed_files=repo["files"], max_flows=0,
        )
        assert len(result["affected_flows"]) <= 25
        assert result["total"] >= len(result["affected_flows"])

    def test_rename_preview_response_is_cut_but_apply_is_not(self, repo):
        """Truncating the response must not truncate the stored refactor."""
        preview = _invoke(
            crg_main.refactor_tool,
            repo_root=repo["root"], mode="rename", old_name="helper_0_0_0",
            new_name="renamed_helper", max_results=1,
        )
        assert preview["truncated"] is True
        assert len(preview["edits"]) == 1
        assert preview["total"] > 1
        # The stored preview still holds every edit, so a dry run reports the
        # full set of files rather than the one shown edit.
        applied = _invoke(
            crg_main.apply_refactor_tool,
            repo_root=repo["root"], refactor_id=preview["refactor_id"],
            dry_run=True,
        )
        assert applied["status"] == "ok"
        assert applied["edits_applied"] >= preview["total"]


class TestBoundValidation:
    """Result bounds are validated the way query.py validates max_results."""

    @pytest.mark.parametrize(
        ("tool", "kwargs"),
        [
            ("get_hub_nodes_tool", {"top_n": 0}),
            ("get_hub_nodes_tool", {"top_n": True}),
            ("get_bridge_nodes_tool", {"top_n": -1}),
            ("get_surprising_connections_tool", {"top_n": 0}),
            ("get_knowledge_gaps_tool", {"max_per_category": 0}),
            ("list_communities_tool", {"max_results": 0}),
            ("list_communities_tool", {"max_members": True}),
            ("get_community_tool", {"max_members": 0}),
            ("get_architecture_overview_tool", {"max_results": 0}),
            ("semantic_search_nodes_tool", {"query": "x", "limit": 0}),
            ("semantic_search_nodes_tool", {"query": "x", "limit": True}),
            ("find_large_functions_tool", {"limit": 0}),
            ("find_large_functions_tool", {"limit": True}),
            ("traverse_graph_tool", {"query": "x", "token_budget": -1}),
            ("traverse_graph_tool", {"query": "x", "token_budget": False}),
            ("list_flows_tool", {"limit": 0}),
            ("get_flow_tool", {"max_steps": 0}),
            ("get_flow_tool", {"max_source_lines": -5}),
            ("get_review_context_tool", {"max_results": 0}),
            ("get_review_context_tool", {"max_files": True}),
            ("get_wiki_page_tool", {"community_name": "x", "max_chars": 0}),
            ("apply_refactor_tool", {"refactor_id": "x", "max_diff_files": 0}),
        ],
    )
    def test_rejects_non_positive_bounds(self, tool, kwargs, repo):
        func = getattr(crg_main, tool)
        with pytest.raises(ValueError, match="greater than or equal to 1"):
            _invoke(func, repo_root=repo["root"], **kwargs)

    def test_refactor_rejects_non_positive_max_results(self, repo):
        with pytest.raises(ValueError, match="greater than or equal to 1"):
            _invoke(
            crg_main.refactor_tool,
                repo_root=repo["root"], mode="dead_code", max_results=0,
            )

    def test_detect_changes_rejects_non_positive_bounds(self, repo):
        with pytest.raises(ValueError, match="greater than or equal to 1"):
            asyncio.run(crg_main.detect_changes_tool(
                repo_root=repo["root"], max_results=0,
            ))

    def test_cross_repo_search_rejects_non_positive_bounds(self):
        with pytest.raises(ValueError, match="greater than or equal to 1"):
            _invoke(crg_main.cross_repo_search_tool, query="x", max_results=0)
