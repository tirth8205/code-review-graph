"""A Dart function owns its body.

tree-sitter-dart puts ``function_body`` beside ``function_signature``, not
inside it, so functions ended on their signature line and every call was
credited to the file.
"""

from pathlib import Path

from code_review_graph.parser import CodeParser

SOURCE = b"""\
void helper() {}

void main() {
  helper();
}

void commented() // why
{
  helper();
}

class A {
  @override
  void block() async {
    await helper();
  }

  static int arrow() => helper();

  void outer() {
    void inner() {
      helper();
    }

    inner();
  }
}
"""


def _parse():
    return CodeParser().parse_bytes(Path("/repo/a.dart"), SOURCE)


def test_function_ends_where_its_body_ends():
    nodes, _ = _parse()
    spans = {n.name: (n.line_start, n.line_end) for n in nodes if n.kind == "Function"}
    assert spans["main"] == (3, 5)
    assert spans["commented"] == (7, 10)
    assert spans["block"] == (14, 16)
    assert spans["arrow"] == (18, 18)
    assert spans["outer"] == (20, 26)
    assert spans["inner"] == (21, 23)


def test_calls_come_from_the_function_that_makes_them():
    _, edges = _parse()
    calls = sorted(
        (e.line, e.source.split("::")[-1], e.target.split("::")[-1])
        for e in edges
        if e.kind == "CALLS"
    )
    assert calls == [
        (4, "main", "helper"),
        (9, "commented", "helper"),
        (15, "A.block", "helper"),
        (18, "A.arrow", "helper"),
        (22, "A.inner", "helper"),
        (25, "A.outer", "A.inner"),
    ]
