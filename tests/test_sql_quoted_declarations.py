"""Quoted SQL declarations retain their final identifier in the graph (#744)."""

from pathlib import Path

import pytest

from code_review_graph.changes import analyze_changes
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser


@pytest.mark.parametrize(("kind", "tail"), [
    ("TABLE", "(id integer)"),
    ("VIEW", "AS SELECT 1"),
    ("FUNCTION", "() RETURNS int AS $$ SELECT 1; $$ LANGUAGE sql"),
])
@pytest.mark.parametrize(("written", "expected"), [
    ('"sales"."invoice.total"', "invoice.total"),
    ('billing."Total Price"', "Total Price"),
    ('"with.dot".plain', "plain"),
    ('"a""b"."c""d"', 'c"d'),
    ('"café"."Été β"', "Été β"),
])
def test_final_identifier_is_one_component(kind, tail, written, expected):
    source = f"CREATE {kind} {written} {tail};".encode()
    nodes, edges = CodeParser().parse_bytes(Path("billing.sql"), source)
    assert [n.name for n in nodes if n.kind != "File"] == [expected]
    assert [e.target for e in edges if e.kind == "CONTAINS"] == [f"billing.sql::{expected}"]


@pytest.mark.parametrize(("written", "expected"), [
    ('"app"."order.refresh"', "order.refresh"),
    ('"a""b".refresh', "refresh"),
    ('app."refresh"', "refresh"),
    ('"résumé ""v2"""', 'résumé "v2"'),
    ('"tenant" . "nightly job"', "nightly job"),
])
def test_quoted_procedure_span_and_dynamic_sql(written, expected):
    sql = f"""-- CREATE PROCEDURE app."comment"()
CREATE OR REPLACE PROCEDURE {written}() AS $proc$
BEGIN
  EXECUTE 'CREATE PROCEDURE bogus()';
  EXECUTE 'CREATE PROCEDURE "quoted bogus"()';
END;
$proc$ LANGUAGE plpgsql;
CREATE VIEW "report"."daily.total" AS SELECT 1;
"""
    nodes, edges = CodeParser().parse_bytes(Path("schema.sql"), sql.encode())
    procs = [n for n in nodes if n.extra.get("sql_kind") == "procedure"]
    assert [(n.name, n.line_start, n.line_end) for n in procs] == [(expected, 2, 7)]
    assert {e.target for e in edges if e.kind == "CONTAINS"} == {
        f"schema.sql::{expected}", "schema.sql::daily.total",
    }


def test_same_line_procedures_after_utf8_prefix():
    sql = (
        """SELECT 'é'; CREATE PROCEDURE "a.b"() AS $$ SELECT 1; $$ LANGUAGE sql; """
        """CREATE PROCEDURE app."c.d"() AS $$ SELECT 2; $$ LANGUAGE sql;"""
    )
    nodes, _ = CodeParser().parse_bytes(Path("same.sql"), sql.encode())
    assert [n.name for n in nodes if n.extra.get("sql_kind") == "procedure"] == ["a.b", "c.d"]


def test_quoted_declarations_survive_build_and_update(tmp_path):
    (tmp_path / ".git").mkdir()
    path = tmp_path / "billing.sql"
    file = path.as_posix()
    sql = """CREATE TABLE "app"."sale.total" (id integer);
CREATE TABLE "app"."refund.total" (id integer);
CREATE PROCEDURE "app"."rebuild.daily"() LANGUAGE plpgsql AS $$
BEGIN
  PERFORM 1;
END;
$$;
"""
    path.write_text(sql, encoding="utf-8")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        assert not full_build(tmp_path, store)["errors"]
        for name in ("sale.total", "refund.total", "rebuild.daily"):
            assert store.get_node(f"{file}::{name}") is not None
        changes = analyze_changes(store, [file], {file: [(5, 5)]})
        assert [f["name"] for f in changes["changed_functions"]] == ["rebuild.daily"]
        path.write_text(sql.replace("rebuild.daily", "rebuild.weekly"), encoding="utf-8")
        assert not incremental_update(tmp_path, store, changed_files=[path.name])["errors"]
        assert store.get_node(f"{file}::rebuild.daily") is None
        assert store.get_node(f"{file}::rebuild.weekly") is not None
        assert {e.target_qualified for e in store.get_edges_by_source(file)
                if e.kind == "CONTAINS"} == {
            f"{file}::sale.total", f"{file}::refund.total", f"{file}::rebuild.weekly",
        }
