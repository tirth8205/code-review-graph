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
    ('"a""b".plain', "plain"),
    ('billing."price ""now"""', 'price "now"'),
    ('"a"."b"."c.d"', "c.d"),
    ('"a""b"."c""d"', 'c"d'),
    ('"café"."Été β"', "Été β"),
])
def test_final_identifier_is_one_component(kind, tail, written, expected):
    source = f"CREATE {kind} {written} {tail};".encode()
    nodes, edges = CodeParser().parse_bytes(Path("billing.sql"), source)
    assert [n.name for n in nodes if n.kind != "File"] == [expected]
    assert [e.target for e in edges if e.kind == "CONTAINS"] == [f"billing.sql::{expected}"]


def test_quoted_declarations_survive_build_and_update(tmp_path):
    (tmp_path / ".git").mkdir()
    path = tmp_path / "billing.sql"
    file = path.as_posix()
    sql = """CREATE TABLE "app"."sale.total" (id integer);
CREATE TABLE "app"."refund.total" (id integer);
CREATE FUNCTION "app"."rebuild.daily"() RETURNS int LANGUAGE plpgsql AS $$
BEGIN
  RETURN 1;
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
