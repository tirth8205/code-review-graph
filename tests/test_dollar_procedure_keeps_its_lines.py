"""A PostgreSQL dollar-quoted procedure keeps its name and lines in awkward files.

Follow-up to merge batch #1401, source PR #1388. Each case here moved a line or
lost a procedure when one step of ``CodeParser._sql_dollar_statement_ends`` was
undone, and no other test noticed:

* tree-sitter counts bytes and the line pass counts characters, so text with
  many multi-byte letters before ``CREATE`` must not shift the procedure;
* with no ``;`` after the closing delimiter, the procedure still ends there;
* only the first ``(`` opens the argument list, so ``numeric(10,2)`` is fine;
* a body that is never closed does not swallow the next procedure;
* an unquoted name may start with a letter outside ASCII.
"""

from pathlib import Path

from code_review_graph.parser import CodeParser


def _procedures(sql: str) -> list[tuple[str, int, int]]:
    nodes, _ = CodeParser().parse_bytes(Path("migration.sql"), sql.encode())
    return [
        (n.name, n.line_start, n.line_end)
        for n in nodes if n.extra.get("sql_kind") == "procedure"
    ]


def test_multi_byte_text_before_create_does_not_move_the_procedure():
    sql = (
        "/* " + "é" * 200 + " */\n"
        "CREATE PROCEDURE p() AS $$\nBEGIN\nEND;\n$$ LANGUAGE plpgsql;\n"
        "\n\n"
        "CREATE PROCEDURE q() AS $$\nBEGIN\nEND;\n$$ LANGUAGE plpgsql;\n"
    )
    assert _procedures(sql) == [("p", 2, 5), ("q", 8, 11)]


def test_procedure_without_a_semicolon_ends_at_its_closing_delimiter():
    sql = "CREATE PROCEDURE p() LANGUAGE plpgsql AS $$\nBEGIN\nNULL;\n$$"
    assert _procedures(sql) == [("p", 1, 4)]


def test_parentheses_inside_the_argument_list_keep_the_procedure():
    sql = "CREATE PROCEDURE p(x numeric(10,2)) AS $$\nBEGIN\nNULL;\n$$;"
    assert _procedures(sql) == [("p", 1, 4)]


def test_unclosed_body_does_not_swallow_the_next_procedure():
    sql = (
        "CREATE PROCEDURE p() AS $q$\nBEGIN\n$x$;\n"
        "CREATE PROCEDURE r() AS $$\nBEGIN\nEND;\n$$;"
    )
    assert [(name, start) for name, start, _ in _procedures(sql)] == [("p", 1), ("r", 4)]


def test_unquoted_name_may_start_with_a_letter_outside_ascii():
    sql = "CREATE PROCEDURE ébat() AS $$\nBEGIN\nNULL;\n$$;"
    assert _procedures(sql) == [("ébat", 1, 4)]
