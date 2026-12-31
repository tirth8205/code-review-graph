"""SQL declaration names that tree-sitter-sql splits are read back whole.

Follow-up to merge batch #1401, source PR #1387. The grammar can end a quoted
name early and put the rest in an ERROR node right after it: at a doubled
quote (``"a""b"``, ```a``b```), or where a dot inside backticks meets a
keyword (```my.table```). Only those ERROR nodes belong to the name: the
``]`` of a T-SQL ``[dbo].[orders]`` does not.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from code_review_graph.parser import CodeParser


def _names(source: str) -> list[str]:
    nodes, _ = CodeParser().parse_bytes(Path("schema.sql"), source.encode())
    return [n.name for n in nodes if n.kind != "File"]


@pytest.mark.parametrize(("kind", "tail"), [
    ("TABLE", "(id integer)"),
    ("VIEW", "AS SELECT 1"),
    ("FUNCTION", "() RETURNS int AS $$ SELECT 1; $$ LANGUAGE sql"),
])
@pytest.mark.parametrize(("written", "expected"), [
    # Spaces round a dot after a doubled quote.
    ('"a""b" . "c"', "c"),
    ('s . "a""b"', 'a"b'),
    # A bracket name is not a quoted name, so its "]" is not joined.
    ("[dbo].[orders]", "orders"),
])
def test_split_name_keeps_its_last_part(kind, tail, written, expected):
    assert _names(f"CREATE {kind} {written} {tail};") == [expected]


@pytest.mark.parametrize(("written", "expected"), [
    ("`a``b`", "a`b"),
    ("`a``b`.`c`", "c"),
    ("`my.table`", "my.table"),
    ("`db`.`my.table`", "my.table"),
    ("db.`my.table`", "my.table"),
    ("`db`.`x.view`", "x.view"),
    # PostgreSQL, Oracle and T-SQL allow $ and # after the first letter.
    ('"a""b".c$d', "c$d"),
])
def test_split_table_name_is_read_whole(written, expected):
    assert _names(f"CREATE TABLE {written} (id integer);") == [expected]


def test_half_typed_backtick_name_drops_the_open_quote():
    assert _names("CREATE TABLE `orders (id integer);") == ["orders"]


def test_name_inside_a_relation_is_read_the_same_way():
    """Some grammar versions put the name in ``relation > object_reference``."""
    source = b'CREATE TABLE "sales"."invoice.total" (id integer);'
    parser = CodeParser()
    tree = parser._get_parser("sql").parse(source)
    create = tree.root_node.children[0].children[0]
    assert create.type == "create_table"
    reference = next(c for c in create.children if c.type == "object_reference")
    relation = SimpleNamespace(type="relation", children=[reference])
    wrapped = SimpleNamespace(
        type="create_table",
        start_point=create.start_point,
        end_point=create.end_point,
        children=[c if c is not reference else relation for c in create.children],
    )
    nodes: list = []
    parser._extract_sql_ddl(wrapped, source, "schema.sql", nodes, [])
    assert [n.name for n in nodes] == ["invoice.total"]
