"""Procedure examples inside PostgreSQL function bodies are not declarations."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser


def migration(tag, example):
    return (
        "-- café\n"
        f'CREATE OR REPLACE FUNCTION app."daily.job"() RETURNS void AS {tag}\n'
        "BEGIN\n"
        f"  {example}\n"
        "END;\n"
        f"{tag} LANGUAGE plpgsql;\n"
        "CREATE PROCEDURE live() AS $$ SELECT 1; $$ LANGUAGE sql;\n"
    )


@pytest.mark.parametrize("tag", ["$$", "$job$"])
@pytest.mark.parametrize("example", [
    "-- CREATE PROCEDURE ghost()",
    "/* CREATE PROCEDURE ghost() */",
    "EXECUTE 'CREATE PROCEDURE ghost()';",
    "EXECUTE $inner$CREATE PROCEDURE ghost()$inner$;",
])
def test_body_does_not_declare_procedures(tag, example):
    sql = migration(tag, example)
    nodes, _ = CodeParser().parse_bytes(Path("migration.sql"), sql.encode())
    assert [(n.name, n.line_start, n.line_end) for n in nodes
            if n.extra.get("sql_kind") == "procedure"] == [("live", 7, 7)]


def test_moving_declaration_into_function_removes_graph_node(tmp_path):
    (tmp_path / ".git").mkdir()
    path = tmp_path / "jobs.sql"
    path.write_text("CREATE PROCEDURE ghost() AS $$ SELECT 1; $$ LANGUAGE sql;", encoding="utf8")
    name = path.as_posix() + "::ghost"
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        assert not full_build(tmp_path, store)["errors"]
        assert store.get_node(name)
        path.write_text(migration("$job$", "-- CREATE PROCEDURE ghost()"), encoding="utf8")
        assert not incremental_update(tmp_path, store, changed_files=[path.name])["errors"]
        assert store.get_node(name) is None
        assert store.get_node(path.as_posix() + "::live")
