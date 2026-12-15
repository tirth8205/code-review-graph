"""A Go type used only through its methods is not dead code.

``func (t *TemplateRenderer) Render()`` names ``TemplateRenderer`` in its
receiver, and dead-code search reads that receiver from the method's params
to see the type is in use. Go method params must keep the receiver for that.
Added with the Go receiver typing of issue #1262, which reads the same
declarations.
"""

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.refactor import find_dead_code


def _write(root: Path, files: dict[str, str]) -> None:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


def test_type_used_through_an_interface_value_is_not_dead(tmp_path):
    (tmp_path / ".git").mkdir()
    _write(tmp_path, {
        "go.mod": "module example.com/demo\n\ngo 1.22\n",
        "render/render.go": (
            "package render\n"
            "\n"
            "type Renderer interface {\n"
            "\tRender() string\n"
            "}\n"
            "\n"
            "type TemplateRenderer struct{}\n"
            "\n"
            "func (t *TemplateRenderer) Render() string {\n"
            '\treturn ""\n'
            "}\n"
            "\n"
            "var Default Renderer = &TemplateRenderer{}\n"
        ),
    })
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        dead = {d["name"] for d in find_dead_code(store) if d["kind"] == "Class"}

    assert "TemplateRenderer" not in dead
