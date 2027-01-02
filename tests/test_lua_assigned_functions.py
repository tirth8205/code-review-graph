"""A Lua function assigned to a field or a name is a function in the graph.

``M.setup = function(opts) ... end`` means the same as
``function M.setup(opts) ... end``, and is how many Neovim plugins are written.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.parser import CodeParser


@pytest.fixture(params=["mod.lua", "mod.luau"])
def parse(request, tmp_path: Path):
    def _parse(source: str):
        path = tmp_path / request.param
        path.write_text(source, encoding="utf-8")
        return CodeParser().parse_file(path)

    return _parse


def _functions(nodes):
    return {(n.parent_name, n.name) for n in nodes if n.kind == "Function"}


def _calls(edges):
    """(caller, callee) with the file part dropped; a call from the file has caller ""."""
    return {
        (e.source.partition("::")[2], e.target.rpartition("::")[2])
        for e in edges if e.kind == "CALLS"
    }


def test_field_function_matches_the_declaration_form(parse):
    assigned, assigned_edges = parse("M.setup = function(opts)\n  helper(opts)\nend\n")
    declared, declared_edges = parse("function M.setup(opts)\n  helper(opts)\nend\n")

    assert _functions(assigned) == {("M", "setup")}
    assert assigned == declared
    assert assigned_edges == declared_edges


def test_call_to_an_assigned_function_links_to_it(parse):
    _, edges = parse(
        "M.setup = function() end\n"
        "local function start()\n  M.setup()\nend\n"
    )
    assert ("start", "M.setup") in _calls(edges)


def test_name_declared_earlier(parse):
    nodes, edges = parse("local later\nlater = function()\n  work()\nend\n")
    assert _functions(nodes) == {(None, "later")}
    assert _calls(edges) == {("later", "work")}


def test_self_field_belongs_to_the_method_table(parse):
    nodes, edges = parse(
        "function Widget:init()\n"
        "  self.on_click = function()\n    fire()\n  end\n"
        "end\n"
    )
    assert _functions(nodes) == {("Widget", "init"), ("Widget", "on_click")}
    assert _calls(edges) == {("Widget.on_click", "fire")}


def test_test_function_kind(parse):
    nodes, _ = parse("M.test_adds = function() end\n")
    assert [(n.kind, n.is_test) for n in nodes if n.name == "test_adds"] == [("Test", True)]


@pytest.mark.parametrize("source", [
    "M[key] = function() work() end\n",
    "M.a, M.b = function() work() end, nil\n",
    "M.a = wrap(function() work() end)\n",
])
def test_other_assignments_add_no_function_and_keep_their_calls(parse, source):
    nodes, edges = parse(source)
    assert _functions(nodes) == set()
    assert ("", "work") in _calls(edges)
