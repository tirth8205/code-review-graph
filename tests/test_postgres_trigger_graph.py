"""PostgreSQL trigger declarations and same-file execution targets (#744)."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.tools.query import query_graph

FUNCTION = (
    "CREATE FUNCTION app.audit() RETURNS trigger "
    "AS $$ BEGIN RETURN NEW; END; $$ LANGUAGE plpgsql;\n"
)
TRIGGER = (
    'CREATE TRIGGER "audit change" BEFORE UPDATE ON app.orders\n'
    "FOR EACH ROW EXECUTE FUNCTION app.audit();\n"
)


@pytest.mark.parametrize("keyword", ["FUNCTION", "PROCEDURE"])
def test_parse_sql_trigger_before_function(keyword):
    sql = TRIGGER.replace("FUNCTION", keyword) + FUNCTION
    nodes, edges = CodeParser()._parse_sql(Path("jobs.sql"), sql.encode())
    [trigger] = [n for n in nodes if n.extra.get("sql_kind") == "trigger"]
    assert (trigger.name, trigger.line_start, trigger.line_end) == ("audit change", 1, 2)
    assert [(e.source, e.target, e.line) for e in edges if e.kind == "CALLS"] == [
        ("jobs.sql::app.orders.audit change", "jobs.sql::audit", 2),
    ]


@pytest.mark.parametrize("functions", [
    "",
    FUNCTION.replace("app.audit", "other.audit"),
    FUNCTION.replace("RETURNS trigger", "RETURNS int"),
    FUNCTION + FUNCTION.replace("audit()", "audit(id int)"),
])
def test_sql_triggers_do_not_guess_targets(functions):
    parser = CodeParser()
    source = (functions + TRIGGER).encode()
    root = parser._get_parser("sql").parse(source).root_node
    nodes, edges = [], []
    parser._sql_triggers(root, source, "jobs.sql", nodes, edges)
    assert [n.name for n in nodes] == ["audit change"]
    assert [e.kind for e in edges] == ["CONTAINS"]


def test_trigger_queries_and_removal(tmp_path):
    (tmp_path / ".git").mkdir()
    path = tmp_path / "jobs.sql"
    path.write_text(FUNCTION + TRIGGER + TRIGGER.replace("orders", "users"), encoding="utf8")
    db = tmp_path / ".code-review-graph" / "graph.db"
    with GraphStore(db) as store:
        assert not full_build(tmp_path, store)["errors"]
    audit = f"{path.as_posix()}::audit"
    triggers = [f"{path.as_posix()}::app.{table}.audit change" for table in ("orders", "users")]
    callers = query_graph("callers_of", audit, repo_root=str(tmp_path))
    assert {r["qualified_name"] for r in callers["results"]} == set(triggers)
    callees = query_graph("callees_of", triggers[0], repo_root=str(tmp_path))
    assert [r["qualified_name"] for r in callees["results"]] == [audit]
    with GraphStore(db) as store:
        path.write_text(FUNCTION, encoding="utf8")
        assert not incremental_update(tmp_path, store, changed_files=[path.name])["errors"]
        assert not any(store.get_node(t) for t in triggers)
        assert not [e for e in store.get_edges_by_target(audit) if e.kind == "CALLS"]
