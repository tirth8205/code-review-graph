"""C# mediator dispatch is flagged through a global using or a full type name (PR #1244).

PR #1244 flags ``Send`` and ``Publish`` calls on a .NET mediator, because the
graph cannot follow them to the handler. It looked for a ``using MediatR;``
in the same file as the call, which misses two common shapes:

* a ``global using MediatR;`` in one file (often ``GlobalUsings.cs``), which
  covers every file in the project;
* a field typed with the full name, ``MediatR.IMediator``, with no using.

The check runs on every flows and architecture call, so it must also seek the
few call targets it wants through an index rather than walk every call edge.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.flows_tools import list_flows

_CONTROLLER = (
    "namespace App;\n"
    "public class Controller {{\n"
    "    private readonly {field_type} _mediator;\n"
    "    public void Run() {{ _mediator.Send(new Ping()); }}\n"
    "}}\n"
)


def _build(root: Path, files: dict[str, str]) -> None:
    past = time.time() - 60
    for name, text in files.items():
        path = root / name
        path.write_text(text, encoding="utf-8")
        os.utime(path, (past, past))
    (root / ".code-review-graph").mkdir()
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        full_build(root, store)
        run_post_processing(store)


def _flagged(root: Path) -> bool:
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        return store.has_unresolved_csharp_mediator_calls()


@pytest.mark.parametrize("namespace", ["MediatR", "Mediator"])
def test_global_using_in_another_file_counts(tmp_path, namespace):
    _build(tmp_path, {
        "GlobalUsings.cs": f"global using {namespace};\n",
        "Controller.cs": _CONTROLLER.format(field_type="IMediator"),
    })

    assert _flagged(tmp_path)
    report = list_flows(repo_root=str(tmp_path))
    assert any("mediator dispatch" in note for note in report.get("warnings", []))


def test_global_using_of_another_namespace_does_not_count(tmp_path):
    _build(tmp_path, {
        "GlobalUsings.cs": "global using System.Text;\n",
        "Controller.cs": _CONTROLLER.format(field_type="IMediator"),
    })

    assert not _flagged(tmp_path)
    assert "warnings" not in list_flows(repo_root=str(tmp_path))


@pytest.mark.parametrize("namespace", ["MediatR", "Mediator"])
def test_fully_qualified_mediator_type_counts(tmp_path, namespace):
    _build(tmp_path, {
        "Controller.cs": _CONTROLLER.format(field_type=f"{namespace}.IMediator"),
    })

    assert _flagged(tmp_path)


def test_fully_qualified_type_from_another_namespace_does_not_count(tmp_path):
    _build(tmp_path, {
        "Controller.cs": _CONTROLLER.format(field_type="Local.IMediator"),
    })

    assert not _flagged(tmp_path)


class _PlanSpy:
    """Stands in for the store's connection and records each query's plan."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.plans: list[list[str]] = []

    def execute(self, sql: str, params=()):
        if "FROM edges AS call" in sql:
            rows = self._conn.execute(f"EXPLAIN QUERY PLAN {sql}", params)
            self.plans.append([row[3] for row in rows])
        return self._conn.execute(sql, params)

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def test_check_seeks_call_targets_through_their_index(tmp_path):
    _build(tmp_path, {
        "Controller.cs": "using MediatR;\n" + _CONTROLLER.format(field_type="IMediator"),
    })
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        conn = store._conn
        spy = _PlanSpy(conn)
        store._conn = spy
        try:
            assert store.has_unresolved_csharp_mediator_calls()
        finally:
            store._conn = conn

    (plan,) = spy.plans
    call_steps = [step for step in plan if step.split()[:2] == ["SEARCH", "call"]
                  or step.split()[:2] == ["SCAN", "call"]]
    assert call_steps, plan
    assert all("idx_edges_target_kind" in step for step in call_steps), plan
