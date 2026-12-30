"""An edit inside a Go or JavaScript function body leaves the file's interface hash alone.

Follow-up to merge batch #1401, source PR #1367. ``incremental_update`` skips
parsing a file's importers again while that hash stays the same, and the
changelog promises this for Go and JavaScript. Each body kind
``_FUNCTION_BODY_QUERIES`` lists is pinned here, and so is the safe failure: a
query the grammar rejects gives no hash, so importers are parsed again and
parsing goes on.
"""

from pathlib import Path

import pytest

from code_review_graph import parser as parser_module
from code_review_graph.constants import INTERFACE_KEY
from code_review_graph.parser import CodeParser


def _interface(name: str, source: str) -> str | None:
    nodes, _ = CodeParser().parse_bytes(Path("/repo") / name, source.encode())
    return nodes[0].extra.get(INTERFACE_KEY)


GO = """\
package shop

type Cart struct{ n int }

func Total(c Cart) int {
\treturn c.n + 1
}

func (c *Cart) Add(n int) {
\tc.n += n
}
"""

JS = """\
export function total(a) {
  return a + 1;
}
export function* ids() {
  yield 2;
}
export const half = function (a) {
  return a / 3;
};
export const pairs = function* () {
  yield 4;
};
export const double = (a) => {
  return a * 5;
};
export class Cart {
  add(n) {
    return n + 6;
  }
}
"""


@pytest.mark.parametrize(("old", "new"), [
    ("c.n + 1", "c.n + 2"),
    ("c.n += n", "c.n -= n"),
], ids=["function", "method"])
def test_go_body_edit_keeps_the_interface(old, new):
    before = _interface("shop.go", GO)
    assert before is not None
    assert _interface("shop.go", GO.replace(old, new)) == before


@pytest.mark.parametrize(("old", "new"), [
    ("a + 1", "a + 10"),
    ("yield 2", "yield 20"),
    ("a / 3", "a / 30"),
    ("yield 4", "yield 40"),
    ("a * 5", "a * 50"),
    ("n + 6", "n + 60"),
], ids=["function", "generator", "function-expression", "generator-expression",
        "arrow", "method"])
def test_javascript_body_edit_keeps_the_interface(old, new):
    before = _interface("cart.js", JS)
    assert before is not None
    assert _interface("cart.js", JS.replace(old, new)) == before


@pytest.mark.parametrize(("name", "source", "old", "new"), [
    ("shop.go", GO, "func Total(c Cart) int", "func Total(c Cart) int64"),
    ("shop.go", GO, "(c *Cart) Add(n int)", "(c *Cart) Add(n int64)"),
    ("cart.js", JS, "total(a)", "total(a, b)"),
    ("cart.js", JS, "add(n)", "add(n, m)"),
])
def test_signature_edit_changes_the_interface(name, source, old, new):
    assert _interface(name, source) != _interface(name, source.replace(old, new))


@pytest.fixture()
def broken_go_query(monkeypatch):
    queries = dict(parser_module._FUNCTION_BODY_QUERIES)
    queries["go"] = "(no_such_node body: (block) @body)"
    monkeypatch.setattr(parser_module, "_FUNCTION_BODY_QUERIES", queries)
    parser_module._function_body_query.cache_clear()
    yield
    parser_module._function_body_query.cache_clear()


def test_query_the_grammar_rejects_gives_no_interface(broken_go_query):
    nodes, _ = CodeParser().parse_bytes(Path("/repo/shop.go"), GO.encode())
    assert INTERFACE_KEY not in nodes[0].extra
    assert {"Total", "Add"} <= {n.name for n in nodes}
