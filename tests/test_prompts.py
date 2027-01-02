"""Tests for MCP prompt templates."""

import re

from fastmcp.prompts import Message

from code_review_graph.prompts import (
    architecture_map_prompt,
    debug_issue_prompt,
    onboard_developer_prompt,
    pre_merge_check_prompt,
    review_changes_prompt,
)


def _text(msg: Message) -> str:
    """Extract the text content from a fastmcp Message."""
    return msg.content.text


def _workflow(messages: list[Message]) -> tuple[str, list[str]]:
    """The title of a prompt's one message, and the tools its steps name."""
    [message] = messages
    title, _, steps = _text(message).partition(" Workflow\n")
    return title.rpartition("## ")[2], re.findall(r"\w+_tool\b", steps)


class TestReviewChangesPrompt:
    def test_steps_name_these_tools_in_order(self):
        assert _workflow(review_changes_prompt()) == ("Review", [
            "get_minimal_context_tool", "detect_changes_tool", "detect_changes_tool",
            "query_graph_tool", "get_affected_flows_tool", "get_review_context_tool",
        ])

    def test_message_has_role_and_content(self):
        result = review_changes_prompt()
        for msg in result:
            assert isinstance(msg, Message)
            assert msg.role == "user"
            assert _text(msg)

    def test_default_base(self):
        result = review_changes_prompt()
        assert "HEAD~1" in _text(result[0])

    def test_custom_base(self):
        content = _text(review_changes_prompt(base="origin/main")[0])
        assert (
            'get_minimal_context_tool('
            'task="review changes against origin/main", base="origin/main")'
            in content
        )
        assert 'detect_changes_tool(base="origin/main", detail_level="minimal")' in content
        assert 'detect_changes_tool(base="origin/main", detail_level="standard")' in content
        assert 'get_affected_flows_tool(base="origin/main", detail_level="minimal")' in content

    def test_mentions_detect_changes_tool(self):
        result = review_changes_prompt()
        assert "detect_changes" in _text(result[0])

    def test_mentions_affected_flows(self):
        result = review_changes_prompt()
        assert "affected_flows" in _text(result[0])

    def test_mentions_test_gaps(self):
        result = review_changes_prompt()
        assert "test" in _text(result[0]).lower()


class TestArchitectureMapPrompt:
    def test_steps_name_these_tools_in_order(self):
        assert _workflow(architecture_map_prompt()) == ("Architecture Mapping", [
            "get_minimal_context_tool", "get_architecture_overview_tool", "list_flows_tool",
            "get_community_tool",
        ])

    def test_message_has_role_and_content(self):
        result = architecture_map_prompt()
        for msg in result:
            assert isinstance(msg, Message)
            assert msg.role == "user"
            assert _text(msg)

    def test_mentions_communities(self):
        result = architecture_map_prompt()
        assert "communities" in _text(result[0]).lower()

    def test_mentions_mermaid(self):
        result = architecture_map_prompt()
        assert "Mermaid" in _text(result[0])


class TestDebugIssuePrompt:
    def test_steps_name_these_tools_in_order(self):
        assert _workflow(debug_issue_prompt()) == ("Debug", [
            "get_minimal_context_tool", "semantic_search_nodes_tool", "query_graph_tool",
            "get_flow_tool", "get_review_context_tool", "get_impact_radius_tool",
        ])

    def test_message_has_role_and_content(self):
        result = debug_issue_prompt()
        for msg in result:
            assert isinstance(msg, Message)
            assert msg.role == "user"
            assert _text(msg)

    def test_includes_description(self):
        result = debug_issue_prompt(description="login fails with 500 error")
        assert "login fails with 500 error" in _text(result[0])

    def test_empty_description(self):
        result = debug_issue_prompt()
        content = _text(result[0])
        assert "debug" in content.lower()

    def test_mentions_search(self):
        result = debug_issue_prompt(description="test issue")
        assert "semantic_search_nodes" in _text(result[0])

    def test_mentions_get_minimal_context_tool(self):
        result = debug_issue_prompt()
        assert "get_minimal_context" in _text(result[0])


class TestOnboardDeveloperPrompt:
    def test_steps_name_these_tools_in_order(self):
        assert _workflow(onboard_developer_prompt()) == ("Onboarding", [
            "get_minimal_context_tool", "list_graph_stats_tool", "get_architecture_overview_tool",
            "list_communities_tool", "list_flows_tool",
        ])

    def test_message_has_role_and_content(self):
        result = onboard_developer_prompt()
        for msg in result:
            assert isinstance(msg, Message)
            assert msg.role == "user"
            assert _text(msg)

    def test_mentions_stats(self):
        result = onboard_developer_prompt()
        assert "list_graph_stats" in _text(result[0])

    def test_mentions_architecture(self):
        result = onboard_developer_prompt()
        assert "architecture" in _text(result[0]).lower()

    def test_mentions_critical_flows(self):
        result = onboard_developer_prompt()
        assert "critical" in _text(result[0]).lower()


class TestPreMergeCheckPrompt:
    def test_steps_name_these_tools_in_order(self):
        assert _workflow(pre_merge_check_prompt()) == ("Pre-Merge Check", [
            "get_minimal_context_tool", "detect_changes_tool", "get_affected_flows_tool",
            "query_graph_tool", "refactor_tool", "find_large_functions_tool",
            "get_impact_radius_tool",
        ])

    def test_message_has_role_and_content(self):
        result = pre_merge_check_prompt()
        for msg in result:
            assert isinstance(msg, Message)
            assert msg.role == "user"
            assert _text(msg)

    def test_default_base(self):
        content = _text(pre_merge_check_prompt()[0])
        assert 'get_minimal_context_tool(task="pre-merge check", base="HEAD~1")' in content
        assert 'detect_changes_tool(base="HEAD~1", detail_level="minimal")' in content

    def test_custom_base(self):
        content = _text(pre_merge_check_prompt(base="origin/develop")[0])
        assert 'get_minimal_context_tool(task="pre-merge check", base="origin/develop")' in content
        assert 'detect_changes_tool(base="origin/develop", detail_level="minimal")' in content
        assert 'get_affected_flows_tool(base="origin/develop", detail_level="minimal")' in content

    def test_mentions_risk_scoring(self):
        result = pre_merge_check_prompt()
        assert "risk" in _text(result[0]).lower()

    def test_mentions_test_gaps(self):
        result = pre_merge_check_prompt()
        assert "tests_for" in _text(result[0])

    def test_mentions_dead_code(self):
        result = pre_merge_check_prompt()
        assert "dead_code" in _text(result[0])


class TestTokenEfficiencyPreamble:
    """All prompts should include the token efficiency preamble."""

    def test_review_has_preamble(self):
        result = review_changes_prompt()
        assert "get_minimal_context" in _text(result[0])
        assert "detail_level" in _text(result[0])

    def test_architecture_has_preamble(self):
        result = architecture_map_prompt()
        assert "get_minimal_context" in _text(result[0])

    def test_debug_has_preamble(self):
        result = debug_issue_prompt()
        assert "get_minimal_context" in _text(result[0])

    def test_onboard_has_preamble(self):
        result = onboard_developer_prompt()
        assert "get_minimal_context" in _text(result[0])

    def test_pre_merge_has_preamble(self):
        result = pre_merge_check_prompt()
        assert "get_minimal_context" in _text(result[0])
