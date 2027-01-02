"""A Ruby method called by its bare name is linked to the method.

``validate`` with no receiver and no parentheses is an ``identifier`` node, as
a local variable is, so these calls were dropped. See: #1433
"""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser


def _bare_calls(tmp_path: Path, body: str) -> list[str]:
    """Names called bare in a method holding *body*, in source order."""
    path = tmp_path / "job.rb"
    path.write_text(
        "class Job\n  def run(given, opt = fallback, *rest, key: 1, &blk)\n"
        f"{body}\n  end\nend\n"
    )
    _, edges = CodeParser().parse_file(path)
    return [
        edge.target.rsplit(".", 1)[-1] for edge in edges
        if edge.kind == "CALLS" and edge.extra.get("bare_name")
    ][1:]  # ``fallback``, the default of ``opt``


@pytest.mark.parametrize(("body", "expected"), [
    ("validate", ["validate"]),
    ("client.push", ["client"]),
    ("save unless skip", ["save", "skip"]),
    ('"#{title}"', ["title"]),
    ("other = other_value", ["other_value"]),
    # A name is a call until something binds it.
    ("total\ntotal = 1\ntotal", ["total"]),
    # Parameters and every form of assignment bind a local.
    ("given; opt; rest; key; blk", []),
    ("a = 1\na", []),
    ("a = a", []),
    ("a ||= 1\na", []),
    ("a, (b, *c) = 1\na; b; c", []),
    ("use(a) if (a = 1)\na", ["a"]),
    ("begin\nrescue Error => e\n  e\nend", []),
    ("for i in rows do i end\ni", ["rows"]),
    ("if /(?<year>\\d+)/ =~ given then year end", []),
    ("case given\nin {name:, age: Integer => years} then name; years\n"
     "in [first, *others] then first; others\nend", []),
    ("given => {name:}\nname", []),
    # A block sees the locals around it and keeps its own.
    ("a = 1\neach_row { |r; s| a; r; s; t = 1; t }\nt", ["t"]),
    ("->(m) { m; flush }", ["flush"]),
    ("rows.map { it + _1 }", ["rows"]),
    # These name a method without calling it.
    ("alias old fresh\ndefined?(thing)", []),
    ("given.name = label", ["label"]),
])
def test_bare_name_is_a_call_unless_it_is_a_local(tmp_path, body, expected):
    assert _bare_calls(tmp_path, body) == expected


def test_nested_definition_has_its_own_locals(tmp_path):
    path = tmp_path / "job.rb"
    path.write_text(
        "class Job\n  def outer\n    a = 1\n    def inner\n      a\n    end\n  end\nend\n"
    )
    _, edges = CodeParser().parse_file(path)
    assert [
        (edge.source.rsplit(".", 1)[-1], edge.line)
        for edge in edges if edge.extra.get("bare_name")
    ] == [("inner", 5)]


def _links(root: Path) -> set[tuple[str, str]]:
    """(caller, callee) of every CALLS edge of a fresh build that names a node."""
    (root / ".git").mkdir(exist_ok=True)
    store = GraphStore(root / "graph.db")
    try:
        full_build(root, store)
        rows = store._conn.execute(
            "SELECT source_qualified, target_qualified FROM edges "
            "WHERE kind = 'CALLS' AND target_qualified LIKE '%::%'"
        ).fetchall()
    finally:
        store.close()
    return {tuple(name.rsplit("/", 1)[-1] for name in row) for row in rows}


def test_bare_call_links_to_own_and_inherited_method(tmp_path):
    (tmp_path / "base.rb").write_text('class Base\n  def connect; "on"; end\nend\n')
    (tmp_path / "job.rb").write_text(
        "require_relative 'base'\n"
        "class Job < Base\n"
        "  def run\n    validate\n    connect\n  end\n"
        "  def validate; true; end\n"
        "end\n"
    )
    links = _links(tmp_path)
    assert ("job.rb::Job.run", "job.rb::Job.validate") in links
    assert ("job.rb::Job.run", "base.rb::Base.connect") in links


def test_superclass_is_recorded(tmp_path):
    path = tmp_path / "models.rb"
    path.write_text(
        "class Plain; end\nclass Job < Base; end\nclass Mail < ::Jobs::Base; end\n"
        "class Point < Struct.new(:x); end\n"
    )
    _, edges = CodeParser().parse_file(path)
    assert [
        (edge.source.rsplit("::", 1)[-1], edge.target)
        for edge in edges if edge.kind == "INHERITS"
    ] == [("Job", "Base"), ("Mail", "Jobs.Base")]


def test_bare_name_never_links_to_an_unrelated_class(tmp_path):
    """``name`` here is the reader ``attr_reader`` makes, not ``Tag.name``."""
    (tmp_path / "models.rb").write_text(
        "class Tag\n  def name; 'x'; end\nend\n"
        "class Post\n  attr_reader :name\n  def title; name; end\nend\n"
    )
    assert not any(target.endswith("Tag.name") for _, target in _links(tmp_path))


def test_script_statement_links_to_its_function(tmp_path):
    (tmp_path / "tool.rb").write_text("def main; end\nmain\n")
    assert ("tool.rb", "tool.rb::main") in _links(tmp_path)


def test_bare_call_in_a_test_keeps_receivers_on_their_own_calls(tmp_path):
    """A bare name on a line must not take the class of a call after it."""
    (tmp_path / "test").mkdir()
    path = tmp_path / "test" / "cart_test.rb"
    path.write_text(
        "class CartTest\n"
        "  def test_total\n    total; Cart.new.total\n  end\n"
        "  def total; 1; end\n"
        "end\n"
    )
    _, edges = CodeParser().parse_file(path)
    totals = [e for e in edges if e.kind == "CALLS" and e.target.endswith("total")]
    assert sorted((e.target.rsplit("::", 1)[-1], e.extra.get("receiver_class"))
                  for e in totals) == [("CartTest.total", None), ("total", "Cart")]
