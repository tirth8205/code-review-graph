"""``this.field.m()`` is a call on the field, whatever else is named ``field`` (#1396)."""

from pathlib import Path

import pytest

from code_review_graph.parser import CodeParser

_CSHARP = """\
class Json { public string Write() { return "Json"; } }
class Sink { public string Write() { return "Sink"; } }

class Use
{
    Json output = new Json();

    string Param(Sink output) { return this.output.Write(); }
    string Local() { Sink output = new Sink(); return this.output.Write(); }
    string Plain(Sink output) { return output.Write(); }
}
"""

_TYPESCRIPT = """\
class Json { Write() { return "Json"; } }
class Sink { Write() { return "Sink"; } }

class Use {
  output: Json = new Json();

  Param(output: Sink) { return this.output.Write(); }
  Local() { const output: Sink = new Sink(); return this.output.Write(); }
  Plain(output: Sink) { return output.Write(); }
}
"""


def _write_targets(path: Path, source: str) -> dict[str, str]:
    path.write_text(source, encoding="utf-8")
    _, edges = CodeParser().parse_file(path)
    return {
        # C# names the target "Class::method" until the graph resolver runs.
        edge.source.rsplit(".", 1)[-1]: edge.target.replace("::", ".")
        for edge in edges
        if edge.kind == "CALLS" and edge.target.endswith("Write")
    }


@pytest.mark.parametrize(
    ("name", "source"),
    [("Use.cs", _CSHARP), ("use.ts", _TYPESCRIPT), ("use.tsx", _TYPESCRIPT)],
)
def test_this_field_is_not_a_shadowing_parameter_or_local(
    tmp_path: Path, name: str, source: str,
) -> None:
    targets = _write_targets(tmp_path / name, source)

    assert targets["Param"].endswith("Json.Write")
    assert targets["Local"].endswith("Json.Write")
    # Without ``this.`` the parameter is what the name means.
    assert targets["Plain"].endswith("Sink.Write")


def test_untyped_field_is_not_given_a_parameter_type(tmp_path: Path) -> None:
    source = _TYPESCRIPT.replace("output: Json = new Json();", "output = new Json();")

    targets = _write_targets(tmp_path / "use.ts", source)

    assert not targets["Param"].endswith("Sink.Write")
    assert not targets["Local"].endswith("Sink.Write")
