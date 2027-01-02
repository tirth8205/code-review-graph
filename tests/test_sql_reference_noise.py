"""SQL examples in comments and literals must not become dependencies (#744)."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser


@pytest.mark.parametrize("example", [
    "-- FROM fake",
    "/* JOIN fake */",
    "SELECT 'INSERT INTO fake';",
    "SELECT 'it''s FROM fake';",
    "SELECT $$FROM fake$$;",
    "SELECT 'CREATE TABLE fake (id int)';",
])
def test_parse_sql_ignores_example_dependencies(example):
    sql = f"-- café\n{example}\nSELECT * FROM live JOIN users ON true;"
    _, edges = CodeParser()._parse_sql(Path("view.sql"), sql.encode())
    assert [(e.target, e.line) for e in edges if e.kind == "IMPORTS_FROM"] == [
        ("live", 3), ("users", 3),
    ]


def test_sql_reference_text_preserves_positions_and_comment_separators():
    parser = CodeParser()
    text = "SELECT 'Été FROM fake' FROM/* sample\nJOIN phantom */orders;"
    source = text.encode()
    root = parser._get_parser("sql").parse(source).root_node
    cleaned = parser._sql_reference_text(root, source, text)
    assert len(cleaned) == len(text)
    assert cleaned.index("\n") == text.index("\n")
    assert cleaned.index("orders") == text.index("orders")
    assert cleaned.split() == ["SELECT", "'", "FROM", "orders;"]


def test_literal_does_not_turn_an_alias_into_a_table():
    _, edges = CodeParser()._parse_sql(Path("view.sql"), b"SELECT * FROM 'data.csv' rows;")
    assert not [e for e in edges if e.kind == "IMPORTS_FROM"]


def test_commented_dependency_disappears_on_update(tmp_path):
    (tmp_path / ".git").mkdir()
    path = tmp_path / "view.sql"
    path.write_text("SELECT * FROM orders;", encoding="utf8")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        def targets():
            return [(e.target_qualified, e.line) for e in store.get_edges_by_source(path.as_posix())
                    if e.kind == "IMPORTS_FROM"]

        assert not full_build(tmp_path, store)["errors"]
        assert targets() == [("orders", 1)]
        path.write_text("-- SELECT * FROM orders;\nSELECT * FROM users;", encoding="utf8")
        assert not incremental_update(tmp_path, store, changed_files=[path.name])["errors"]
        assert targets() == [("users", 2)]
