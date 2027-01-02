"""The Cypher export writes a newline, a carriage return and a tab as escapes.

``export_neo4j_cypher`` writes one statement per line, and its header tells
the reader to paste the file into Neo4j Browser. A name or a path that holds
a raw newline used to be written as it was, so one statement spilled over two
lines. This ran only in the opt-in ``exports`` suite before, as an expected
failure. These run in the default suite.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.exports import _cypher_escape, export_neo4j_cypher
from code_review_graph.graph import GraphStore
from code_review_graph.parser import EdgeInfo, NodeInfo

# A name with every character the export must escape, in an order that shows
# the backslash is handled first.
ODD_NAME = "it's a \\n that is text\nthen a real newline\r\n\ta tab"
# The same without the carriage return, which the graph store does not keep.
STORED_NAME = ODD_NAME.replace("\r", "")


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        ("a\nb", "a\\nb"),
        ("a\rb", "a\\rb"),
        ("a\tb", "a\\tb"),
        ("a\r\nb", "a\\r\\nb"),
        ("a\\nb", "a\\\\nb"),  # a backslash and an n stay two characters
        ("a'b", "a\\'b"),
        ("plain", "plain"),
        ("", ""),
        ("a\fb", "a\\fb"),
        ("a\x0bb", "a\\u000Bb"),
        ("a\x1cb\x1dc\x1ed", "a\\u001Cb\\u001Dc\\u001Ed"),
        ("a\x85b", "a\\u0085b"),
        ("a\u2028b\u2029c", "a\\u2028b\\u2029c"),
        (ODD_NAME, "it\\'s a \\\\n that is text\\nthen a real newline\\r\\n\\ta tab"),
    ],
)
def test_cypher_escape(raw: str, escaped: str):
    assert _cypher_escape(raw) == escaped


def _unescape(literal: str) -> str:
    """Read the inside of a Cypher single-quoted literal back into its text."""
    escapes = {"n": "\n", "r": "\r", "t": "\t", "f": "\f", "'": "'", "\\": "\\"}
    out: list[str] = []
    index = 0
    while index < len(literal):
        char = literal[index]
        if char == "\\" and literal[index + 1] == "u":
            out.append(chr(int(literal[index + 2:index + 6], 16)))
            index += 6
        elif char == "\\":
            out.append(escapes[literal[index + 1]])
            index += 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


# Every character ``str.splitlines`` ends a line at.
LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


@pytest.mark.parametrize(
    "raw", ["a\nb", "a\rb", "a\tb", "a\\nb", "a'b\\", ODD_NAME, LINE_BREAKS, "\\u2028"]
)
def test_an_escaped_literal_reads_back_as_the_same_text(raw: str):
    assert _unescape(_cypher_escape(raw)) == raw


def test_no_line_break_character_is_left_in_an_escaped_literal():
    escaped = _cypher_escape("a" + "b".join(LINE_BREAKS) + "c")
    assert escaped.splitlines() == [escaped]
    assert escaped == (
        "a\\nb\\rb\\u000Bb\\fb\\u001Cb\\u001Db\\u001Eb\\u0085b\\u2028b\\u2029c"
    )


def _node(name: str, path: str) -> NodeInfo:
    return NodeInfo(
        kind="Function", name=name, file_path=path, line_start=1, line_end=2,
        language="python", parent_name=None, params=None, return_type=None,
        modifiers=None, is_test=False, extra={},
    )


def test_every_statement_stays_on_one_line(tmp_path: Path):
    store = GraphStore(tmp_path / "graph.db")
    try:
        store.upsert_node(_node(STORED_NAME, "odd\tdir/a.py"))
        store.upsert_node(_node("plain", "b.py"))
        odd = f"odd\tdir/a.py::{STORED_NAME}"
        store.upsert_edge(EdgeInfo(
            kind="CALLS", source=odd, target="b.py::plain", file_path="odd\tdir/a.py", line=1,
        ))
        store.commit()
        out = export_neo4j_cypher(store, tmp_path / "graph.cypher")
    finally:
        store.close()

    text = out.read_bytes().decode("utf-8")
    assert "\t" not in text
    lines = text.split("\n")
    # Two header lines, a blank, two nodes, a blank, one edge.
    assert len(lines) == 7, lines
    assert lines[0].startswith("//") and lines[1].startswith("//")
    assert lines[2] == "" and lines[5] == ""
    nodes, edge = lines[3:5], lines[6]
    assert all(line.startswith("CREATE (:Function {") and line.endswith("});") for line in nodes)
    assert edge.startswith("MATCH (a {qualified_name: '")
    assert edge.endswith("CREATE (a)-[:CALLS]->(b);")

    escaped = _cypher_escape(odd)
    assert sum(f"qualified_name: '{escaped}'" in line for line in nodes) == 1
    assert f"(a {{qualified_name: '{escaped}'}})" in edge
    assert _unescape(escaped) == odd
