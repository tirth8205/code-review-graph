"""Receivers of C# ``?.`` calls.

tree-sitter-c-sharp 0.25 puts the call inside the conditional access; earlier
versions put it around the access. Both must give the same calls (#1354).
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    CSHARP_IDENTITY_VERSION,
    full_build,
    incremental_update,
)
from code_review_graph.parser import CodeParser


@pytest.mark.parametrize(("statement", "expected"), [
    ("x?.Run();", {("x", "Run")}),
    ("x?.Run<int>();", {("x", "Run<int>")}),
    ("x?.Run(y?.Stop());", {("x", "Run"), ("y", "Stop")}),
    # The first call hangs from ``x``; the next ones from its result.
    ("x?.Run()?.Stop();", {("x", "Run"), (None, "Stop")}),
    ("x?.Run().Stop();", {("x", "Run"), (None, "Stop")}),
    ("x?.Run().Field?.Stop();", {("x", "Run"), (None, "Stop")}),
    # ``x`` is not the receiver of a call on one of its members.
    ("x?.field?.Run();", {(None, "Run")}),
    ("x?.field.Run();", {(None, "Run")}),
    ("x.field?.Run();", {(None, "Run")}),
    ("x?[0]?.Run();", {(None, "Run")}),
    ("Make()?.Run();", {(None, "Make"), (None, "Run")}),
    ("x?.Run;", set()),
])
def test_each_call_in_a_conditional_chain_keeps_its_own_receiver(statement, expected):
    source = f"class C {{ void Go(Service x, Service y) {{ {statement} }} }}"
    _, edges = CodeParser().parse_bytes(Path("Calls.cs"), source.encode())

    calls = [edge for edge in edges if edge.kind == "CALLS"]

    assert len(calls) == len(expected)
    assert {
        (call.extra.get("receiver"), call.target.rsplit("::", 1)[-1]) for call in calls
    } == expected
    assert all(call.source.endswith("::C.Go") for call in calls)


def test_update_adds_the_calls_missing_from_an_older_graph(tmp_path):
    (tmp_path / ".git").mkdir()
    source = tmp_path / "Caller.cs"
    source.write_text(
        "namespace App; class Service { public void Run() {} }\n"
        "class Caller { void Go(Service x) { x?.Run(); } }\n",
        encoding="utf-8",
    )
    with (
        patch("code_review_graph.incremental.get_all_tracked_files", return_value=["Caller.cs"]),
        GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store,
    ):
        full_build(tmp_path, store)
        store._conn.execute("DELETE FROM edges WHERE kind = 'CALLS'")
        store.set_metadata("csharp_identity_version", "6")

        incremental_update(tmp_path, store, changed_files=[])

        calls = [edge for edge in store.get_all_edges() if edge.kind == "CALLS"]
        assert [(call.source_qualified, call.target_qualified) for call in calls] == [
            (f"{source}::App.Caller.Go", f"{source}::App.Service.Run"),
        ]
        assert store.get_metadata("csharp_identity_version") == CSHARP_IDENTITY_VERSION
