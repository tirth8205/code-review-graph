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


def test_sql_dollar_statement_ends_counts_characters_and_matches_outer_tag():
    parser = CodeParser()
    sql = migration("$job$", "EXECUTE $inner$CREATE PROCEDURE ghost()$inner$;")
    source = sql.encode()
    root = parser._get_parser("sql").parse(source).root_node
    procedures, ends = parser._sql_dollar_statement_ends(root, source)
    live = sql.index("CREATE PROCEDURE live")
    assert list(procedures) == [live]
    assert procedures[live].name == "live"
    assert procedures[live].arguments == sql.index("()", live)
    assert list(ends.items()) == [
        (sql.index("$job$"), sql.rindex("$job$") + len("$job$")),
        (live, sql.rindex("$$")),
    ]


def test_sql_procedure_headers_preserves_fallback_on_both_sides():
    parser = CodeParser()
    sql = ("CREATE PROCEDURE app.first_job();\n"
           + migration("$$", "-- CREATE PROCEDURE ghost()")
           + "CREATE PROCEDURE last_job();")
    source = sql.encode()
    root = parser._get_parser("sql").parse(source).root_node
    procedures, ends = parser._sql_dollar_statement_ends(root, source)
    assert list(parser._sql_procedure_headers(sql, procedures, ends)) == [
        (0, sql.index("()"), "first_job"),
        (sql.index("CREATE PROCEDURE live"), sql.index("()", sql.index("live")), "live"),
        (sql.index("CREATE PROCEDURE last_job"), sql.rindex("()"), "last_job"),
    ]


def test_parse_sql_repeated_function_bodies_keep_real_procedures():
    sql = migration("$a$", "-- CREATE PROCEDURE fake_a()")
    sql += migration("$b$", "EXECUTE 'CREATE PROCEDURE fake_b()';").replace("live", "next_job")
    nodes, edges = CodeParser()._parse_sql(Path("jobs.sql"), sql.encode())
    assert [(n.name, n.line_start) for n in nodes if n.extra.get("sql_kind") == "procedure"] == [
        ("live", 7), ("next_job", 14),
    ]
    assert not any("fake_" in e.target for e in edges)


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
