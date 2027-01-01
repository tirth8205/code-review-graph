"""Quoted FROM and JOIN names should match SQL declaration names."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser


def test_sql_table_refs_keeps_fallback_offsets_and_filters_keywords():
    sql = "-- café\nSELECT * FROM app.users JOIN orders ON true; SELECT * FROM (SELECT 1);"
    assert list(CodeParser._sql_table_refs(sql)) == [
        (sql.index("FROM"), 0, "users"),
        (sql.index("JOIN"), 0, "orders"),
    ]
    assert not list(CodeParser._sql_table_refs("SELECT EXTRACT(year FROM DATE '2025-01-01')"))
    assert list(CodeParser._sql_table_refs("FROM date JOIN app.date")) == [
        (0, 0, "date"), (10, 0, "date"),
    ]


def test_sql_quoted_relations_reserves_only_identifier_spans():
    parser = CodeParser()
    sql = '-- café\nSELECT * FROM app."Été JOIN old" t JOIN "a""b" b ON true;'
    source = sql.encode()
    root = parser._get_parser("sql").parse(source).root_node
    assert list(parser._sql_quoted_relations(root, source, sql)) == [
        (sql.index("FROM"), sql.index(" t JOIN"), "Été JOIN old"),
        (sql.rindex("JOIN"), sql.index(" b ON"), 'a"b'),
    ]


def test_parse_sql_quoted_relation_wins_over_prefix_and_later_duplicate():
    sql = ('SELECT * FROM app."orders JOIN old"\n'
           'JOIN app.users ON true\nJOIN "users" ON true;')
    _, edges = CodeParser()._parse_sql(Path("query.sql"), sql.encode())
    assert [(e.target, e.line) for e in edges if e.kind == "IMPORTS_FROM"] == [
        ("orders JOIN old", 1), ("users", 2),
    ]


def references(sql):
    _, edges = CodeParser().parse_bytes(Path("query.sql"), sql.encode())
    return [(e.target, e.line) for e in edges if e.kind == "IMPORTS_FROM"]


@pytest.mark.parametrize(("written", "name"), [
    ('app."sales.total"', "sales.total"),
    ('"billing"."order"', "order"),
    ('"my.schema".items', "items"),
    ('"a""b"', 'a"b'),
    ('"a""b"."c""d"', 'c"d'),
    ('"orders JOIN archive"', "orders JOIN archive"),
    ('/* source */ "a.b"', "a.b"),
    ('app . "Été β"', "Été β"),
])
def test_quoted_relations(written, name):
    assert references(f"-- café\nSELECT * FROM {written} t;") == [(name, 2)]


def test_mixed_joins_preserve_first_occurrence():
    sql = ('SELECT * FROM ordinary\nJOIN "line items" ON true\n'
           'JOIN app."line items" ON true\nJOIN last_table ON true;')
    assert references(sql) == [("ordinary", 1), ("line items", 2), ("last_table", 4)]


def test_quoted_text_is_not_a_relation():
    assert references("""SELECT 'FROM "fake"'; -- JOIN "wrong" """) == []


@pytest.mark.parametrize("target", ['"Orders"', 'public."Orders"', 'ONLY public."Orders"'])
@pytest.mark.parametrize("nested", [False, True])
def test_delete_from_quoted_target(target, nested):
    sql = f"DELETE FROM {target}"
    if nested:
        sql = f'-- café\n{sql} WHERE id IN (SELECT id FROM "stale ids");'
        assert references(sql) == [("Orders", 2), ("stale ids", 2)]
    else:
        assert references(sql) == [("Orders", 1)]


def test_incremental_update_replaces_quoted_target(tmp_path):
    (tmp_path / ".git").mkdir()
    path = tmp_path / "query.sql"
    path.write_text('SELECT * FROM app."sale.total";', encoding="utf8")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        def targets():
            return [e.target_qualified for e in store.get_edges_by_source(path.as_posix())
                    if e.kind == "IMPORTS_FROM"]

        assert not full_build(tmp_path, store)["errors"]
        assert targets() == ["sale.total"]
        path.write_text('SELECT * FROM "app"."new total";', encoding="utf8")
        assert not incremental_update(tmp_path, store, changed_files=[path.name])["errors"]
        assert targets() == ["new total"]
