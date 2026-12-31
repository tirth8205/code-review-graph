"""Recover line ranges for PostgreSQL's dollar-quoted procedures (#744)."""

import subprocess
import sys
from pathlib import Path

import pytest

from code_review_graph.changes import analyze_changes
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser


@pytest.mark.parametrize("dialect", ["postgres", "oracle", "mysql"])
def test_long_procedure_scripts_parse_in_a_child_process(tmp_path, dialect):
    """A native crash in tree-sitter must fail this case without taking down pytest."""
    if dialect == "postgres":
        sql = "CREATE PROCEDURE refresh() AS $$ BEGIN PERFORM 1; END; $$ LANGUAGE plpgsql;\n"
        sql += "".join(f"CREATE TABLE t{i}(id int);\n" for i in range(300))
    elif dialect == "oracle":
        sql = "".join(
            f"CREATE PROCEDURE refresh{i} AS\nBEGIN\nSELECT * FROM v$session;\nEND;\n/\n"
            for i in range(70)
        )
    else:
        sql = "DELIMITER $$\n" + "".join(
            f"CREATE PROCEDURE refresh{i}()\nBEGIN\nSELECT 1;\nEND$$\n" for i in range(80)
        )
    path = tmp_path / "long.sql"
    path.write_text(sql, encoding="utf-8")
    script = """
import sys
from pathlib import Path
from code_review_graph.parser import CodeParser
path = Path(sys.argv[1])
nodes, _ = CodeParser().parse_bytes(path, path.read_bytes())
assert any(node.extra.get("sql_kind") == "procedure" for node in nodes)
"""
    subprocess.run([sys.executable, "-c", script, str(path)], check=True, timeout=60)


@pytest.mark.parametrize("declaration", ["users%ROWTYPE", "users.id%TYPE"])
def test_dollar_body_preserves_calls_until_the_closing_delimiter(declaration):
    sql = (
        "CREATE OR REPLACE PROCEDURE app.refresh() AS $proc$\n"
        f"DECLARE r {declaration};\n"
        "BEGIN\n  PERFORM lookup(1);\n  CALL audit('café');\nEND;\n"
        "$proc$ LANGUAGE plpgsql; SELECT outside_call();\n"
    )
    _, edges = CodeParser().parse_bytes(Path("migration.sql"), sql.encode())
    calls = {e.target for e in edges if e.kind == "CALLS" and e.source.endswith("::refresh")}
    assert calls == {"lookup", "audit"}


@pytest.mark.parametrize("tag", ["$$", "$procedure_body$"])
@pytest.mark.parametrize("language_after", [False, True])
def test_dollar_quoted_procedure_covers_its_body(tag, language_after):
    language_before = "" if language_after else "LANGUAGE plpgsql "
    trailer = "\nLANGUAGE plpgsql" if language_after else ""
    statement = (
        f"CREATE OR REPLACE PROCEDURE app.refresh() {language_before}AS {tag}\n"
        "BEGIN\n"
        "  PERFORM app.lookup(1);\n"
        "  PERFORM 'CREATE TABLE not_a_statement';\n"
        "END;\n"
        f"{tag}{trailer};"
    )
    source = (statement + "\nCREATE TABLE next_table(id int);\n").encode()
    nodes, _ = CodeParser().parse_bytes(Path("migration.sql"), source)
    [proc] = [node for node in nodes if node.extra.get("sql_kind") == "procedure"]

    assert (proc.name, proc.line_start, proc.line_end) == (
        "refresh", 1, statement.count("\n") + 1,
    )
    assert next(node for node in nodes if node.name == "next_table").line_start == (
        proc.line_end + 1
    )


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ('app."run.batch"', "run.batch"),
        ('"My Schema"."say""Hi"', 'say"Hi'),
        ('"Admin".refresh', "refresh"),
        ('"app.refresh"', "app.refresh"),
        ('db.public."order.jobs"', "order.jobs"),
        ("refresh /* name */ ", "refresh"),
        ("public./* note */refresh", "refresh"),
        ("public/* note */.refresh", "refresh"),
        ('"public" /* ( */ . /* ) */ "run (batch)"', "run (batch)"),
    ],
)
def test_quoted_procedure_names_keep_the_last_identifier(declared, expected):
    sql = (
        f"CREATE OR REPLACE PROCEDURE {declared}() LANGUAGE plpgsql AS $proc$\n"
        "BEGIN\n"
        "  PERFORM 1;\n"
        "END;\n"
        "$proc$;\n"
        "CREATE PROCEDURE next_proc() AS $$ SELECT 1; $$ LANGUAGE sql;\n"
    )
    nodes, edges = CodeParser().parse_bytes(Path("migration.sql"), sql.encode())
    assert [(n.name, n.line_start, n.line_end) for n in nodes if n.kind == "Function"] == [
        (expected, 1, 5), ("next_proc", 6, 6),
    ]
    assert [e.target for e in edges if e.kind == "CONTAINS"] == [
        f"migration.sql::{expected}", "migration.sql::next_proc",
    ]


def test_identifiers_with_comment_markers_do_not_hide_calls_or_the_next_procedure():
    sql = (
        'CREATE PROCEDURE "a/*b"() AS $p$\n'
        "DECLARE r users%ROWTYPE;\n"
        "BEGIN PERFORM lookup(1); END;\n"
        '$p$ LANGUAGE plpgsql; CREATE PROCEDURE "café--"() AS $$ SELECT 1; $$ LANGUAGE sql; '
        'CREATE PROCEDURE x. -- a label\n"last.job"() AS $$ SELECT 2; $$ LANGUAGE sql;\n'
    )
    nodes, edges = CodeParser().parse_bytes(Path("migration.sql"), sql.encode())
    assert [(n.name, n.line_start, n.line_end) for n in nodes if n.kind == "Function"] == [
        ("a/*b", 1, 4), ("café--", 4, 4), ("last.job", 4, 5),
    ]
    assert [(e.source, e.target) for e in edges if e.kind == "CALLS"] == [
        ("migration.sql::a/*b", "lookup"),
    ]


@pytest.mark.parametrize(
    "comment", ["", "/* before body */ ", "-- before body\n", "/* a /* b */ c */ "],
)
def test_procedure_text_in_a_dollar_body_is_not_another_declaration(comment):
    sql = (
        f"CREATE PROCEDURE refresh() AS {comment}$$\n"
        "BEGIN\n"
        "  -- CREATE PROCEDURE in_comment()\n"
        "  PERFORM 'CREATE PROCEDURE in_text()';\n"
        "END;\n"
        "$$ LANGUAGE plpgsql;\n"
    )
    nodes, _ = CodeParser().parse_bytes(Path("migration.sql"), sql.encode())
    assert [(n.name, n.line_end) for n in nodes if n.kind == "Function"] == [
        ("refresh", sql.count("\n")),
    ]


@pytest.mark.parametrize(("declared", "expected"), [
    ("refresh", "refresh"),
    ('"jobs"."refresh daily"', "refresh daily"),
])
def test_change_inside_postgres_procedure_maps_to_its_symbol(tmp_path, declared, expected):
    migration = tmp_path / "migration.sql"
    migration.write_text(
        f"CREATE PROCEDURE {declared}() AS $$\n"
        "BEGIN\n"
        "  PERFORM app.lookup(1);\n"
        "END;\n"
        "$$ LANGUAGE plpgsql;\n"
        "CREATE PROCEDURE clear() AS $$ SELECT 1; $$ LANGUAGE sql;\n",
        encoding="utf-8",
    )
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        path = migration.as_posix()
        analysis = analyze_changes(store, [path], {path: [(3, 3)]})

    assert [symbol["name"] for symbol in analysis["changed_functions"]] == [expected]


def test_unclosed_nested_comments_are_scanned_once(monkeypatch):
    """A comment PostgreSQL never closes runs to the end, so later ones are not scanned again."""
    pattern = CodeParser._PG_COMMENT_DELIMITER
    scans = []

    class CountingPattern:
        def finditer(self, source, pos):
            scans.append(pos)
            return pattern.finditer(source, pos)

    monkeypatch.setattr(CodeParser, "_PG_COMMENT_DELIMITER", CountingPattern())
    sql = (
        "CREATE PROCEDURE p(\n" + "/* a /* b */ x int,\n" * 50
        + ") AS $$ SELECT 1; $$ LANGUAGE sql;\n"
    )
    nodes, _ = CodeParser().parse_bytes(Path("migration.sql"), sql.encode())

    assert len(scans) == 1
    assert [n.name for n in nodes if n.kind == "Function"] == ["p"]
