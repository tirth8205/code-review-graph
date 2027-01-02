"""Tests for change impact analysis (changes.py)."""

import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph.changes import (
    _parse_numstat,
    _parse_unified_diff,
    analyze_changes,
    compute_file_churn,
    compute_risk_score,
    map_changes_to_nodes,
    parse_git_diff_ranges,
    risk_signals,
)
from code_review_graph.flows import store_flows, trace_flows
from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo, normalize_file_path


class TestChanges:
    def setup_method(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()  # release the handle before GraphStore reopens it on Windows
        self.store = GraphStore(self.tmp.name)

    def teardown_method(self):
        self.store.close()
        Path(self.tmp.name).unlink(missing_ok=True)

    # -- helpers --

    def _add_func(
        self,
        name: str,
        path: str = "app.py",
        parent: str | None = None,
        is_test: bool = False,
        line_start: int = 1,
        line_end: int = 10,
        extra: dict | None = None,
    ) -> int:
        node = NodeInfo(
            kind="Test" if is_test else "Function",
            name=name,
            file_path=path,
            line_start=line_start,
            line_end=line_end,
            language="python",
            parent_name=parent,
            is_test=is_test,
            extra=extra or {},
        )
        nid = self.store.upsert_node(node, file_hash="abc")
        self.store.commit()
        return nid

    def _add_call(self, source_qn: str, target_qn: str, path: str = "app.py") -> None:
        edge = EdgeInfo(
            kind="CALLS",
            source=source_qn,
            target=target_qn,
            file_path=path,
            line=5,
        )
        self.store.upsert_edge(edge)
        self.store.commit()

    def _add_tested_by(self, production_qn: str, test_qn: str, path: str = "app.py") -> None:
        # TESTED_BY edges are stored as source=production, target=test
        # by the parser. See: #515
        edge = EdgeInfo(
            kind="TESTED_BY",
            source=production_qn,
            target=test_qn,
            file_path=path,
            line=1,
        )
        self.store.upsert_edge(edge)
        self.store.commit()

    # ---------------------------------------------------------------
    # parse_git_diff_ranges / _parse_unified_diff
    # ---------------------------------------------------------------

    def test_parse_unified_diff_basic(self):
        """Parses a simple unified diff into file -> range mappings."""
        diff = (
            "diff --git a/foo.py b/foo.py\n"
            "--- a/foo.py\n"
            "+++ b/foo.py\n"
            "@@ -10,3 +10,5 @@ def foo():\n"
            "+    new line\n"
            "+    another\n"
        )
        result = _parse_unified_diff(diff)
        assert "foo.py" in result
        assert len(result["foo.py"]) == 1
        start, end = result["foo.py"][0]
        assert start == 10
        assert end == 14  # 10 + 5 - 1

    def test_parse_unified_diff_multiple_hunks(self):
        """Parses a diff with multiple hunks in one file."""
        diff = (
            "diff --git a/bar.py b/bar.py\n"
            "--- a/bar.py\n"
            "+++ b/bar.py\n"
            "@@ -5,2 +5,3 @@ class Bar:\n"
            "+    x\n"
            "@@ -20,1 +21,4 @@ def method():\n"
            "+    y\n"
        )
        result = _parse_unified_diff(diff)
        assert "bar.py" in result
        assert len(result["bar.py"]) == 2
        assert result["bar.py"][0] == (5, 7)   # 5 + 3 - 1
        assert result["bar.py"][1] == (21, 24)  # 21 + 4 - 1

    def test_parse_unified_diff_single_line(self):
        """Parses a diff where count is omitted (single line change)."""
        diff = (
            "--- a/x.py\n"
            "+++ b/x.py\n"
            "@@ -1 +1 @@\n"
            "+changed\n"
        )
        result = _parse_unified_diff(diff)
        assert "x.py" in result
        assert result["x.py"][0] == (1, 1)

    def test_parse_unified_diff_deletion_only(self):
        """Handles pure deletion hunks (+start,0)."""
        diff = (
            "--- a/del.py\n"
            "+++ b/del.py\n"
            "@@ -10,3 +10,0 @@ some context\n"
        )
        result = _parse_unified_diff(diff)
        assert "del.py" in result
        # Count=0 means deletion, start=end
        assert result["del.py"][0] == (10, 10)

    def test_parse_unified_diff_multiple_files(self):
        """Parses a diff spanning two files."""
        diff = (
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -1,2 +1,3 @@\n"
            "+x\n"
            "--- a/b.py\n"
            "+++ b/b.py\n"
            "@@ -5,1 +5,2 @@\n"
            "+y\n"
        )
        result = _parse_unified_diff(diff)
        assert "a.py" in result
        assert "b.py" in result

    def test_parse_unified_diff_quoted_path_with_a_trailing_tab(self):
        """Git adds a tab after a quoted name that has a space (PR #1340)."""
        diff = (
            "diff --git a/a.py b/a.py\n"
            "--- a/a.py\n"
            "+++ b/a.py\n"
            "@@ -2 +2 @@\n"
            "+    return 2\n"
            'diff --git "a/\\346\\227\\247 x.py" "b/\\346\\226\\260 x.py"\n'
            'rename from "\\346\\227\\247 x.py"\n'
            'rename to "\\346\\226\\260 x.py"\n'
            '--- "a/\\346\\227\\247 x.py"\t\n'
            '+++ "b/\\346\\226\\260 x.py"\t\n'
            "@@ -2 +1,0 @@\n"
            "-second = 2\n"
        )
        result = _parse_unified_diff(diff)
        assert result == {"a.py": [(2, 2)], "新 x.py": [(1, 1)]}
        assert result.deletions["新 x.py"].old_path == "旧 x.py"

    def test_parse_unified_diff_added_line_like_a_header_stays_in_its_file(self):
        """An added line ``++ b/other.py`` reads ``+++ b/other.py`` (PR #1340)."""
        diff = (
            "diff --git a/notes.txt b/notes.txt\n"
            "--- a/notes.txt\n"
            "+++ b/notes.txt\n"
            "@@ -1,0 +2 @@\n"
            "+++ b/other.py\n"
            "@@ -5 +6 @@\n"
            "+changed\n"
        )
        result = _parse_unified_diff(diff)
        assert result == {"notes.txt": [(2, 2), (6, 6)]}

    def test_parse_git_diff_ranges_error_handling(self):
        """Returns empty dict when git command fails."""
        result = parse_git_diff_ranges("/nonexistent/path", base="HEAD~1")
        assert result == {}

    # ---------------------------------------------------------------
    # map_changes_to_nodes
    # ---------------------------------------------------------------

    def test_map_changes_to_nodes_overlap(self):
        """Finds nodes whose line ranges overlap the changed lines."""
        self._add_func("func_a", path="app.py", line_start=5, line_end=15)
        self._add_func("func_b", path="app.py", line_start=20, line_end=30)
        self._add_func("func_c", path="app.py", line_start=35, line_end=45)

        # Change lines 10-25: overlaps func_a (5-15) and func_b (20-30)
        changed_ranges = {"app.py": [(10, 25)]}
        nodes = map_changes_to_nodes(self.store, changed_ranges)

        names = {n.name for n in nodes}
        assert "func_a" in names
        assert "func_b" in names
        assert "func_c" not in names

    def test_map_changes_to_nodes_no_overlap(self):
        """Returns empty when no nodes overlap the changed lines."""
        self._add_func("func_a", path="app.py", line_start=5, line_end=10)

        changed_ranges = {"app.py": [(50, 60)]}
        nodes = map_changes_to_nodes(self.store, changed_ranges)
        assert len(nodes) == 0

    def test_map_changes_to_nodes_deduplication(self):
        """Deduplicates nodes by qualified name when overlapping multiple ranges."""
        self._add_func("func_a", path="app.py", line_start=5, line_end=20)

        # Two ranges that both overlap func_a.
        changed_ranges = {"app.py": [(6, 8), (15, 18)]}
        nodes = map_changes_to_nodes(self.store, changed_ranges)
        assert len(nodes) == 1
        assert nodes[0].name == "func_a"

    def test_map_changes_to_nodes_different_files(self):
        """Maps changes across different files."""
        self._add_func("func_x", path="x.py", line_start=1, line_end=10)
        self._add_func("func_y", path="y.py", line_start=1, line_end=10)

        changed_ranges = {
            "x.py": [(3, 5)],
            "y.py": [(3, 5)],
        }
        nodes = map_changes_to_nodes(self.store, changed_ranges)
        names = {n.name for n in nodes}
        assert "func_x" in names
        assert "func_y" in names

    # ---------------------------------------------------------------
    # compute_risk_score
    # ---------------------------------------------------------------

    def test_risk_score_range(self):
        """Risk score is always between 0 and 1."""
        self._add_func("simple_func")
        node = self.store.get_node("app.py::simple_func")
        assert node is not None
        score = compute_risk_score(self.store, node)
        assert 0.0 <= score <= 1.0

    def test_risk_score_untested_is_higher(self):
        """Untested functions score higher than tested ones."""
        self._add_func("untested_func", path="a.py", line_start=1, line_end=10)
        self._add_func("tested_func", path="b.py", line_start=1, line_end=10)
        self._add_func("test_tested_func", path="test_b.py", is_test=True)
        self._add_tested_by("b.py::tested_func", "test_b.py::test_tested_func", "test_b.py")

        untested = self.store.get_node("a.py::untested_func")
        tested = self.store.get_node("b.py::tested_func")
        assert untested is not None
        assert tested is not None

        untested_score = compute_risk_score(self.store, untested)
        tested_score = compute_risk_score(self.store, tested)
        # Untested gets 0.30, tested gets 0.05 for test coverage component.
        assert untested_score > tested_score

    def test_risk_score_test_lifecycle_method_has_no_untested_penalty(self):
        """A lifecycle method in test code has no coverage to lack (#865)."""
        self._add_func("setUp", path="tests/test_a.py", line_start=1, line_end=10)
        node = self.store.get_node("tests/test_a.py::setUp")
        assert node is not None

        assert compute_risk_score(self.store, node) == 0.0

    def test_risk_score_production_lifecycle_name_keeps_untested_penalty(self):
        """The exemption is a name, so production code keeps its coverage risk."""
        for name, path in (("__init__", "service.py"), ("setUp", "installer.py")):
            self._add_func(name, path=path, line_start=1, line_end=10)
            node = self.store.get_node(f"{path}::{name}")
            assert node is not None

            assert compute_risk_score(self.store, node) == pytest.approx(0.30)

    def test_risk_score_security_keywords_boost(self):
        """Functions with security keywords score higher."""
        self._add_func("process_data", path="a.py")
        self._add_func("verify_auth_token", path="b.py")

        normal = self.store.get_node("a.py::process_data")
        secure = self.store.get_node("b.py::verify_auth_token")
        assert normal is not None
        assert secure is not None

        normal_score = compute_risk_score(self.store, normal)
        secure_score = compute_risk_score(self.store, secure)
        assert secure_score > normal_score

    def test_security_keywords_ignore_directories_above_the_checkout(self, tmp_path):
        """A keyword in the checkout's own path must not flag every symbol.

        ``sign`` is a security keyword, so a repository cloned into
        ``design-system/`` used to score every node as security-sensitive.
        """
        root = tmp_path / "design-system"
        path = normalize_file_path(root / "app" / "calc.py")
        self.store.set_metadata("repo_root", str(root))
        self._add_func("add", path=path)
        node = self.store.get_node(f"{path}::add")
        assert node is not None

        assert risk_signals(self.store, node)["security"]["score"] == 0.0

        # A File node is named by its absolute path; that must not leak in.
        self.store.upsert_node(
            NodeInfo(
                kind="File", name=path, file_path=path, line_start=1, line_end=3,
                language="python",
            ),
            file_hash="abc",
        )
        self.store.commit()
        file_node = self.store.get_node(path)
        assert file_node is not None
        assert risk_signals(self.store, file_node)["security"]["score"] == 0.0

    def test_security_keywords_still_match_directories_inside_the_repo(self, tmp_path):
        """A keyword in a directory below the repository root still counts."""
        root = tmp_path / "shop"
        path = normalize_file_path(root / "auth" / "views.py")
        self.store.set_metadata("repo_root", str(root))
        self._add_func("index", path=path)
        node = self.store.get_node(f"{path}::index")
        assert node is not None

        assert risk_signals(self.store, node)["security"]["score"] == pytest.approx(0.20)

    def test_risk_score_with_callers(self):
        """Functions with many callers get a caller count bonus."""
        self._add_func("popular_func", path="lib.py")
        for i in range(10):
            caller_name = f"caller_{i}"
            self._add_func(caller_name, path=f"c{i}.py")
            self._add_call(f"c{i}.py::{caller_name}", "lib.py::popular_func", f"c{i}.py")

        self._add_func("lonely_func", path="other.py")

        popular = self.store.get_node("lib.py::popular_func")
        lonely = self.store.get_node("other.py::lonely_func")
        assert popular is not None
        assert lonely is not None

        popular_score = compute_risk_score(self.store, popular)
        lonely_score = compute_risk_score(self.store, lonely)
        assert popular_score > lonely_score

    def test_risk_score_with_flow_membership(self):
        """Nodes participating in flows get a flow participation bonus."""
        # Build a flow: entry -> helper
        self._add_func("entry", path="app.py", line_start=1, line_end=10)
        self._add_func("helper", path="app.py", line_start=15, line_end=25)
        self._add_call("app.py::entry", "app.py::helper")

        flows = trace_flows(self.store)
        store_flows(self.store, flows)

        # helper participates in a flow.
        helper = self.store.get_node("app.py::helper")
        assert helper is not None

        # An isolated node with no flows.
        self._add_func("isolated", path="iso.py")
        isolated = self.store.get_node("iso.py::isolated")
        assert isolated is not None

        helper_score = compute_risk_score(self.store, helper)
        isolated_score = compute_risk_score(self.store, isolated)
        # helper should have flow participation bonus.
        assert helper_score >= isolated_score

    def test_risk_score_weighted_by_flow_criticality(self):
        """Nodes in high-criticality flows score higher than low-criticality."""
        # Build two separate flows with different criticality
        self._add_func("hi_entry", path="hi.py", line_start=1, line_end=5)
        self._add_func("hi_func", path="hi.py", line_start=10, line_end=20)
        self._add_call("hi.py::hi_entry", "hi.py::hi_func")

        self._add_func("lo_entry", path="lo.py", line_start=1, line_end=5)
        self._add_func("lo_func", path="lo.py", line_start=10, line_end=20)
        self._add_call("lo.py::lo_entry", "lo.py::lo_func")

        flows = trace_flows(self.store)
        store_flows(self.store, flows)

        # Manually set different criticality values
        self.store._conn.execute(
            "UPDATE flows SET criticality = 0.9 "
            "WHERE name = 'hi_entry'"
        )
        self.store._conn.execute(
            "UPDATE flows SET criticality = 0.1 "
            "WHERE name = 'lo_entry'"
        )
        self.store.commit()

        hi = self.store.get_node("hi.py::hi_func")
        lo = self.store.get_node("lo.py::lo_func")
        assert hi and lo

        hi_score = compute_risk_score(self.store, hi)
        lo_score = compute_risk_score(self.store, lo)
        assert hi_score > lo_score, (
            f"High-criticality flow node ({hi_score}) should score "
            f"higher than low-criticality ({lo_score})"
        )

    # ---------------------------------------------------------------
    # analyze_changes
    # ---------------------------------------------------------------

    def test_analyze_changes_returns_expected_keys(self):
        """analyze_changes returns all expected top-level keys."""
        self._add_func("changed_func", path="app.py", line_start=1, line_end=10)
        result = analyze_changes(
            self.store,
            changed_files=["app.py"],
            changed_ranges={"app.py": [(1, 10)]},
        )
        assert "summary" in result
        assert "risk_score" in result
        assert "changed_functions" in result
        assert "changed_yaml_paths" in result
        assert "affected_flows" in result
        assert "test_gaps" in result
        assert "review_priorities" in result

    def test_yaml_changes_use_occurrence_ranges_without_test_gap_scoring(self):
        node = NodeInfo(
            kind="YamlPath",
            name="$.services[*].metadata.tier",
            file_path="config.yml",
            line_start=2,
            line_end=100,
            language="yaml",
            identity_name="yaml:0:$.services[*].metadata.tier",
            extra={
                "schema_path": "$.services[*].metadata.tier",
                "value_type": "str",
                "occurrence_count": 2,
                "range_samples": [[2, 10], [90, 100]],
                "lines_truncated": False,
            },
        )
        self.store.upsert_node(node, file_hash="yaml")
        self.store.commit()

        assert map_changes_to_nodes(self.store, {"config.yml": [(50, 50)]}) == []
        result = analyze_changes(
            self.store,
            changed_files=["config.yml"],
            changed_ranges={"config.yml": [(95, 95)]},
        )

        assert result["changed_functions"] == []
        assert result["test_gaps"] == []
        yaml_path = result["changed_yaml_paths"][0]
        assert yaml_path["name"] == "$.services[*].metadata.tier"
        assert yaml_path["yaml"]["schema_path"] == "$.services[*].metadata.tier"
        assert yaml_path["yaml"]["value_type"] == "str"
        assert yaml_path["yaml"]["occurrence_count"] == 2
        assert "schema_path" not in yaml_path
        assert "value_type" not in yaml_path
        assert "1 changed YAML path(s)" in result["summary"]

    def test_analyze_changes_risk_score_range(self):
        """Overall risk score is between 0 and 1."""
        self._add_func("func_a", path="app.py", line_start=1, line_end=10)
        result = analyze_changes(
            self.store,
            changed_files=["app.py"],
            changed_ranges={"app.py": [(1, 10)]},
        )
        assert 0.0 <= result["risk_score"] <= 1.0

    def test_analyze_detects_test_gaps(self):
        """Changed functions without TESTED_BY edges are flagged as test gaps."""
        self._add_func("untested_a", path="app.py", line_start=1, line_end=10)
        self._add_func("untested_b", path="app.py", line_start=15, line_end=25)
        self._add_func("tested_c", path="app.py", line_start=30, line_end=40)

        # Only tested_c has a test.
        self._add_func("test_c", path="test_app.py", is_test=True)
        self._add_tested_by("app.py::tested_c", "test_app.py::test_c", "test_app.py")

        result = analyze_changes(
            self.store,
            changed_files=["app.py"],
            changed_ranges={"app.py": [(1, 40)]},
        )
        gap_names = {g["name"] for g in result["test_gaps"]}
        assert "untested_a" in gap_names
        assert "untested_b" in gap_names
        assert "tested_c" not in gap_names

    def test_analyze_changes_with_flows(self):
        """analyze_changes detects affected flows."""
        self._add_func("handler", path="routes.py", line_start=1, line_end=10)
        self._add_func("service", path="services.py", line_start=1, line_end=10)
        self._add_call("routes.py::handler", "services.py::service", "routes.py")

        flows = trace_flows(self.store)
        store_flows(self.store, flows)

        result = analyze_changes(
            self.store,
            changed_files=["services.py"],
            changed_ranges={"services.py": [(1, 10)]},
        )
        assert [flow["name"] for flow in result["affected_flows"]] == ["handler"]

    def test_analyze_changes_lifecycle_methods_not_test_gaps(self):
        """Lifecycle and construction methods are exempt from gaps (#850)."""
        self._add_func("setUp", path="thing_test_helper.py",
                       line_start=1, line_end=5)
        self._add_func("tearDown", path="thing_test_helper.py",
                       line_start=6, line_end=10)
        self._add_func("__construct", path="thing.php",
                       line_start=1, line_end=5)
        self._add_func("realMethod", path="thing.php",
                       line_start=6, line_end=20)

        result = analyze_changes(
            self.store,
            changed_files=["thing_test_helper.py", "thing.php"],
            changed_ranges={
                "thing_test_helper.py": [(1, 10)],
                "thing.php": [(1, 20)],
            },
        )
        gap_names = {g["name"] for g in result["test_gaps"]}
        assert "setUp" not in gap_names
        assert "tearDown" not in gap_names
        assert "__construct" not in gap_names
        assert "realMethod" in gap_names

    def test_analyze_changes_flows_with_relative_cli_paths(self):
        """Relative changed_files still hit flows stored under absolute paths.

        Real builds store absolute node paths while the CLI passes
        repo-relative diff paths, which made detect-changes report
        "0 affected flow(s)" where the MCP tool reported them (#848).
        """
        repo_root = "/repo" if not Path("C:/").exists() else "C:/repo"
        routes_abs = f"{repo_root}/routes.py"
        services_abs = f"{repo_root}/services.py"
        self._add_func("handler", path=routes_abs, line_start=1, line_end=10)
        self._add_func("service", path=services_abs, line_start=1, line_end=10)
        self._add_call(
            f"{routes_abs}::handler",
            f"{services_abs}::service",
            routes_abs,
        )

        flows = trace_flows(self.store)
        store_flows(self.store, flows)

        result = analyze_changes(
            self.store,
            changed_files=["services.py"],
            changed_ranges={services_abs: [(1, 10)]},
            repo_root=repo_root,
        )
        assert [flow["name"] for flow in result["affected_flows"]] == ["handler"]

    def test_analyze_changes_review_priorities_ordered(self):
        """Review priorities are ordered by descending risk score."""
        # Create several functions with varying risk levels.
        self._add_func("safe_func", path="app.py", line_start=1, line_end=5)
        self._add_func("auth_handler", path="app.py", line_start=10, line_end=20)

        result = analyze_changes(
            self.store,
            changed_files=["app.py"],
            changed_ranges={"app.py": [(1, 20)]},
        )
        priorities = result["review_priorities"]

        assert len(priorities) >= 2

        risk_scores = [priority["risk_score"] for priority in priorities]
        assert risk_scores == sorted(risk_scores, reverse=True)

    def test_analyze_changes_fallback_no_ranges(self):
        """Falls back to all nodes in files when no ranges provided."""
        self._add_func("func_a", path="app.py", line_start=1, line_end=10)
        self._add_func("func_b", path="app.py", line_start=15, line_end=25)
        self._add_func("elsewhere", path="other.py", line_start=1, line_end=10)

        result = analyze_changes(
            self.store,
            changed_files=["app.py"],
            changed_ranges=None,
        )
        assert {func["name"] for func in result["changed_functions"]} == {"func_a", "func_b"}

    # ---------------------------------------------------------------
    # detect_changes_func (integration)
    # ---------------------------------------------------------------

    def test_detect_changes_tool_no_changes(self):
        """detect_changes_func returns clean result when no changes detected."""
        from code_review_graph.tools import detect_changes_func

        # Patch _get_store to use our test store, and change discovery to
        # come back empty.
        with (
            patch("code_review_graph.tools.review._get_store") as mock_get_store,
            patch(
                "code_review_graph.tools.review.discover_review_changes",
                return_value=([], "HEAD~1"),
            ),
            # Prevent the tool from closing our shared store, then restore the
            # real method so teardown releases the database handle on Windows.
            patch.object(self.store, "close"),
        ):
            mock_get_store.return_value = (self.store, Path("/fake/repo"))

            result = detect_changes_func(base="HEAD~1", repo_root="/fake/repo")
            assert result["status"] == "ok"
            assert result["risk_score"] == 0.0
            assert result["changed_functions"] == []
            assert result["test_gaps"] == []
        assert getattr(self.store.close, "__func__", None) is GraphStore.close

    def test_detect_changes_tool_reports_an_undiscoverable_diff_as_an_error(self):
        """The MCP tool must not flatten "could not look" into the all-clear.

        ``test_detect_changes_tool_no_changes`` above pins what a genuinely
        clean tree looks like: ``status: ok`` and an empty analysis. A git
        that could not be run has to be distinguishable from that, or a
        client cannot tell a reviewed pull request from an unreviewed one.
        """
        from code_review_graph.errors import ChangeDiscoveryError
        from code_review_graph.tools import detect_changes_func

        with (
            patch("code_review_graph.tools.review._get_store") as mock_get_store,
            patch(
                "code_review_graph.tools.review.discover_review_changes",
                side_effect=ChangeDiscoveryError(
                    "could not determine the changes: git could not be run"
                ),
            ),
            patch.object(self.store, "close"),
        ):
            mock_get_store.return_value = (self.store, Path("/fake/repo"))

            result = detect_changes_func(base="HEAD~1", repo_root="/fake/repo")

        assert result["status"] == "error"
        assert "could not determine the changes" in result["error"]

    def test_detect_changes_tool_asks_for_a_working_vcs(self):
        """The distinction is requested at the call, not hoped for.

        ``discover_review_changes`` is the chain now, and it passes
        ``require_vcs=True`` to all three of its steps; that wiring is pinned
        by ``test_incremental.TestDiscoverReviewChanges``. What this test
        keeps is the end of the contract that matters here: the tool goes
        through the chain rather than calling raw git helpers that report a
        failure as an empty list.
        """
        from code_review_graph.tools import detect_changes_func

        with (
            patch("code_review_graph.tools.review._get_store") as mock_get_store,
            patch(
                "code_review_graph.tools.review.discover_review_changes",
                return_value=([], "HEAD~1"),
            ) as discover,
            patch(
                "code_review_graph.tools.review.get_changed_files",
                create=True,
            ) as raw_changed,
            patch.object(self.store, "close"),
        ):
            mock_get_store.return_value = (self.store, Path("/fake/repo"))
            detect_changes_func(base="HEAD~1", repo_root="/fake/repo")

        discover.assert_called_once_with(Path("/fake/repo"), "HEAD~1", notes=[])
        raw_changed.assert_not_called()

    @pytest.mark.parametrize("func_name,module", [
        ("detect_changes_func", "review"),
        ("get_affected_flows_func", "review"),
        ("get_review_context", "review"),
        ("get_impact_radius", "query"),
    ])
    def test_every_review_tool_reports_a_discovery_failure(
        self, func_name, module,
    ):
        """None of the four may render "could not look" as the all-clear.

        Each one has a "no changed files detected" branch that a client acts
        on. A discovery failure -- git missing, or a budget exhausted -- says
        nothing about the working tree, so it has to arrive as
        ``status: error`` instead (#262).
        """
        import importlib

        from code_review_graph.errors import ChangeDiscoveryError

        tools_module = importlib.import_module(
            f"code_review_graph.tools.{module}"
        )
        func = getattr(tools_module, func_name)

        with (
            patch(f"code_review_graph.tools.{module}._get_store") as mock_get_store,
            patch(
                f"code_review_graph.tools.{module}.discover_review_changes",
                side_effect=ChangeDiscoveryError(
                    "could not determine the changes: git timed out after 5s."
                ),
            ),
            patch.object(self.store, "close"),
        ):
            mock_get_store.return_value = (self.store, Path("/fake/repo"))
            result = func(repo_root="/fake/repo")

        assert result["status"] == "error", func_name
        assert "could not determine the changes" in result["error"]
        # And it must not read like the clean-tree answer.
        assert "No changed files detected" not in str(result.get("summary", ""))

    def test_detect_changes_tool_with_changes(self):
        """detect_changes_func returns full analysis for changed files."""
        from code_review_graph.tools import detect_changes_func

        self._add_func("my_func", path="/fake/repo/app.py", line_start=1, line_end=10)

        with (
            patch("code_review_graph.tools.review._get_store") as mock_get_store,
            patch(
                "code_review_graph.tools.review.discover_review_changes",
                return_value=(["app.py"], "HEAD~1"),
            ),
            patch(
                "code_review_graph.tools.review.parse_git_diff_ranges",
                return_value={"app.py": [(1, 10)]},
            ),
            patch.object(self.store, "close"),
        ):
            mock_get_store.return_value = (self.store, Path("/fake/repo"))

            result = detect_changes_func(base="HEAD~1", repo_root="/fake/repo")
            assert result["status"] == "ok"
            assert "changed_functions" in result
            assert "risk_score" in result
            assert "test_gaps" in result
            assert "review_priorities" in result
        assert getattr(self.store.close, "__func__", None) is GraphStore.close

    def test_detect_changes_tool_uses_one_resolved_review_base(self):
        """File discovery and line ranges must use the same merge base.

        Discovery resolves the base itself and hands it back, so the line
        ranges have to be read against the ref discovery actually used, not
        against the raw ``origin/main`` the caller passed. The chain's own
        end of this contract is covered by
        ``test_incremental.TestDiscoverReviewChanges``.
        """
        from code_review_graph.tools import detect_changes_func

        self._add_func("my_func", path="/fake/repo/app.py", line_start=1, line_end=10)

        with (
            patch("code_review_graph.tools.review._get_store") as mock_get_store,
            patch(
                "code_review_graph.tools.review.discover_review_changes",
                return_value=(["app.py"], "merge-base-sha"),
            ) as discover,
            patch(
                "code_review_graph.tools.review.resolve_review_base",
            ) as resolve,
            patch(
                "code_review_graph.tools.review.parse_diff_ranges",
                return_value={"app.py": [(1, 10)]},
            ) as parse_ranges,
            patch.object(self.store, "close"),
        ):
            root = Path("/fake/repo")
            mock_get_store.return_value = (self.store, root)

            result = detect_changes_func(base="origin/main", repo_root=str(root))

        assert result["status"] == "ok"
        discover.assert_called_once_with(root, "origin/main", notes=[])
        # Resolving again outside the chain would spend the discovery budget
        # a second time and could pick a different ref. require_vcs is the
        # chain's own business now; TestDiscoverReviewChanges pins it.
        resolve.assert_not_called()
        parse_ranges.assert_called_once_with(str(root), "merge-base-sha")
        assert getattr(self.store.close, "__func__", None) is GraphStore.close


class TestAnalyzeChangesFunctionCap:
    """Regression tests for O(N) slowdown when PR touches many functions."""

    def setup_method(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()  # release the handle before GraphStore reopens it on Windows
        self.store = GraphStore(self.tmp.name)

    def teardown_method(self):
        self.store.close()
        Path(self.tmp.name).unlink(missing_ok=True)

    def _add_funcs(self, count: int, path: str = "app.py") -> None:
        for i in range(count):
            node = NodeInfo(
                kind="Function", name=f"func_{i}", file_path=path,
                line_start=i * 10 + 1, line_end=i * 10 + 9, language="python",
            )
            self.store.upsert_node(node, file_hash="abc")
        self.store.commit()

    def test_changed_funcs_capped(self, monkeypatch):
        """analyze_changes processes at most CRG_MAX_CHANGED_FUNCS functions."""
        monkeypatch.setenv("CRG_MAX_CHANGED_FUNCS", "10")
        self._add_funcs(20)

        result = analyze_changes(self.store, changed_files=["app.py"])

        assert len(result["changed_functions"]) == 10
        assert result["functions_truncated"] is True
        assert "CRG_MAX_CHANGED_FUNCS" in result["summary"]

    def test_no_truncation_below_cap(self, monkeypatch):
        """analyze_changes processes all functions when count is below cap."""
        monkeypatch.setenv("CRG_MAX_CHANGED_FUNCS", "50")
        self._add_funcs(5)

        result = analyze_changes(self.store, changed_files=["app.py"])

        assert len(result["changed_functions"]) == 5
        assert result["functions_truncated"] is False


class TestAnalyzeChangesInternalParseRemap:
    """Regression tests for #528: CLI detect-changes mapped 0 functions.

    The graph stores absolute native paths (see ``full_build``), but
    ``parse_diff_ranges`` keys are forward-slash paths relative to the
    repo root.  On Windows the LIKE-suffix fallback can never bridge
    "src/app.py" to "C:\\repo\\src\\app.py", so analyze_changes must remap
    internally-parsed diff keys to absolute native paths — mirroring what
    tools/review.py already does for the MCP path.
    """

    def setup_method(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()  # release the handle before GraphStore reopens it on Windows
        self.store = GraphStore(self.tmp.name)

    def teardown_method(self):
        self.store.close()
        Path(self.tmp.name).unlink(missing_ok=True)

    def _add_func_at(self, abs_path: str) -> None:
        node = NodeInfo(
            kind="Function", name="greet", file_path=abs_path,
            line_start=1, line_end=10, language="python",
        )
        self.store.upsert_node(node, file_hash="abc")
        self.store.commit()

    def _spy_map_changes(self, captured: dict):
        """Wrap the real map_changes_to_nodes, capturing changed_ranges."""
        def _spy(store, changed_ranges):
            captured["ranges"] = changed_ranges
            return map_changes_to_nodes(store, changed_ranges)
        return _spy

    def test_internal_parse_remaps_relative_keys_to_absolute(self, tmp_path):
        """Forward-slash relative diff keys become absolute POSIX paths."""
        abs_path = (tmp_path / "src" / "app.py").as_posix()
        self._add_func_at(abs_path)

        captured: dict = {}
        with (
            patch(
                "code_review_graph.changes.parse_diff_ranges",
                return_value={"src/app.py": [(2, 3)]},
            ),
            patch(
                "code_review_graph.changes.map_changes_to_nodes",
                side_effect=self._spy_map_changes(captured),
            ),
        ):
            result = analyze_changes(
                self.store,
                changed_files=["src/app.py"],
                repo_root=str(tmp_path),
            )

        # The internal-parse branch must produce absolute keys under root.
        assert list(captured["ranges"]) == [abs_path]
        assert captured["ranges"][abs_path] == [(2, 3)]
        # And those keys must hit the absolute-stored node directly.
        assert any(f["name"] == "greet" for f in result["changed_functions"])

    def test_internal_parse_preserves_already_absolute_keys(self, tmp_path):
        """Keys that are already absolute are not double-joined."""
        abs_path = (tmp_path / "src" / "app.py").as_posix()
        self._add_func_at(abs_path)

        captured: dict = {}
        with (
            patch(
                "code_review_graph.changes.parse_diff_ranges",
                return_value={abs_path: [(2, 3)]},
            ),
            patch(
                "code_review_graph.changes.map_changes_to_nodes",
                side_effect=self._spy_map_changes(captured),
            ),
        ):
            result = analyze_changes(
                self.store,
                changed_files=[abs_path],
                repo_root=str(tmp_path),
            )

        assert list(captured["ranges"]) == [abs_path]
        assert any(f["name"] == "greet" for f in result["changed_functions"])

    def test_explicit_changed_ranges_not_remapped(self, tmp_path):
        """The explicit changed_ranges path (MCP) must stay untouched."""
        node = NodeInfo(
            kind="Function", name="rel_func", file_path="app.py",
            line_start=1, line_end=10, language="python",
        )
        self.store.upsert_node(node, file_hash="abc")
        self.store.commit()

        captured: dict = {}
        with (
            patch(
                "code_review_graph.changes.map_changes_to_nodes",
                side_effect=self._spy_map_changes(captured),
            ),
        ):
            result = analyze_changes(
                self.store,
                changed_files=["app.py"],
                changed_ranges={"app.py": [(2, 3)]},
                repo_root=str(tmp_path),
            )

        # No remapping: keys passed through exactly as the caller gave them.
        assert list(captured["ranges"]) == ["app.py"]
        assert any(f["name"] == "rel_func" for f in result["changed_functions"])


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a deterministic, non-interactive Git command in *repo*."""
    return subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=Test",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        capture_output=True,
        check=True,
        cwd=repo,
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=10,
    )


class TestFileChurn:
    """Per-file commit counts used by opt-in temporal risk scoring."""

    def test_parse_nul_numstat_preserves_tabs_and_newlines_in_paths(self):
        unusual = "src/has\ttab\nand-newline.py"
        raw = f"3\t1\tsrc/app.py\0-\t-\t{unusual}\0" + "1\t0\tsrc/app.py\0"

        assert _parse_numstat(raw) == {
            "src/app.py": 2,
            unusual: 1,
        }

    def test_compute_file_churn_counts_commits(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init", "-q")

        app = repo / "app.py"
        app.write_text("a = 1\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-q", "-m", "one")

        app.write_text("a = 2\n", encoding="utf-8")
        util = repo / "util.py"
        util.write_text("b = 1\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "two")

        assert compute_file_churn(str(repo)) == {
            "app.py": 2,
            "util.py": 1,
        }

    def test_invalid_environment_window_is_fail_soft(self, monkeypatch):
        monkeypatch.setenv("CRG_CHURN_WINDOW_DAYS", "not-an-integer")
        with patch("code_review_graph.changes.subprocess.run") as run:
            assert compute_file_churn("/repo") == {}
        run.assert_not_called()

    def test_git_log_uses_nul_terminated_paths(self):
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="1\t0\tapp.py\0", stderr="",
        )
        with patch(
            "code_review_graph.changes.subprocess.run",
            return_value=completed,
        ) as run:
            assert compute_file_churn("/repo", window_days=30) == {"app.py": 1}

        command = run.call_args.args[0]
        assert "-z" in command
        assert "--no-renames" in command


class TestRiskScoreChurn:
    def setup_method(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = GraphStore(self.tmp.name)
        self.store.upsert_node(NodeInfo(
            kind="Function",
            name="hot_func",
            file_path="app.py",
            line_start=1,
            line_end=10,
            language="python",
        ))
        self.store.commit()

    def teardown_method(self):
        self.store.close()
        Path(self.tmp.name).unlink(missing_ok=True)

    def test_churn_is_default_off_and_saturates_at_point_fifteen(self):
        node = self.store.get_node("app.py::hot_func")
        assert node is not None

        baseline = compute_risk_score(self.store, node)
        assert compute_risk_score(self.store, node, churn_counts=None) == baseline
        saturated = compute_risk_score(
            self.store, node, churn_counts={"app.py": 10},
        )
        extreme = compute_risk_score(
            self.store, node, churn_counts={"app.py": 10_000},
        )

        assert saturated - baseline == pytest.approx(0.15)
        assert extreme == saturated

    def test_analyze_changes_matches_absolute_graph_paths(self, tmp_path):
        absolute = str(tmp_path / "app.py")
        self.store.upsert_node(NodeInfo(
            kind="Function",
            name="absolute_hot_func",
            file_path=absolute,
            line_start=1,
            line_end=10,
            language="python",
        ))
        self.store.commit()
        kwargs = {
            "changed_files": [absolute],
            "changed_ranges": {absolute: [(1, 2)]},
            "repo_root": str(tmp_path),
        }

        baseline = analyze_changes(self.store, **kwargs)
        with patch(
            "code_review_graph.changes.compute_file_churn_with_status",
            return_value=({"app.py": 10}, "ok"),
        ):
            churned = analyze_changes(self.store, include_churn=True, **kwargs)

        assert churned["risk_score"] - baseline["risk_score"] == pytest.approx(0.15)

    def test_analyze_changes_does_not_compute_churn_by_default(self, tmp_path):
        with patch(
            "code_review_graph.changes.compute_file_churn_with_status",
        ) as churn:
            analyze_changes(
                self.store,
                changed_files=["app.py"],
                changed_ranges={"app.py": [(1, 2)]},
                repo_root=str(tmp_path),
            )
        churn.assert_not_called()
