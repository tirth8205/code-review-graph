"""Quoted FROM and JOIN names should match SQL declaration names."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser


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
