"""A function's own import hides a same-named binding of an enclosing function.

From review of promotion PR #1403. When ``outer(helper)`` holds an inner
function that runs ``from util import helper`` and then calls ``helper()``,
the call reaches the imported function, not the outer parameter. The import
binds the name in the inner scope, so the outward search for a shadowing
binding stops there, and the call resolves through the import as before.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph

_MAIN = (
    "from util import helper\n"
    "from util import helper as run\n"
    "\n"
    "\n"
    "def outer(helper):\n"
    "    def inner():\n"
    "        from util import helper\n"
    "        return helper()\n"
    "    return inner, helper()\n"
    "\n"
    "\n"
    "def aliased(run):\n"
    "    def inner_alias():\n"
    "        from util import helper as run\n"
    "        return run()\n"
    "    return inner_alias\n"
    "\n"
    "\n"
    "def by_local(fn):\n"
    "    helper = fn\n"
    "\n"
    "    def inner_local():\n"
    "        import util\n"
    "        from util import helper\n"
    "        return helper()\n"
    "    return inner_local\n"
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _calls(path: Path) -> dict[str, list[tuple[str, dict]]]:
    _, edges = CodeParser().parse_file(path)
    out: dict[str, list[tuple[str, dict]]] = {}
    for edge in edges:
        if edge.kind == "CALLS":
            src = edge.source.rsplit("::", 1)[-1]
            out.setdefault(src, []).append((edge.target, edge.extra))
    return out


def test_inner_import_beats_outer_parameter(tmp_path):
    util = _write(tmp_path / "util.py", "def helper():\n    return 1\n")
    main = _write(tmp_path / "main.py", _MAIN)
    imported = f"{util.as_posix()}::helper"
    calls = _calls(main)

    [(target, extra)] = calls["inner"]
    assert target == imported
    assert "shadowed_bare_call" not in extra

    [(target, extra)] = calls["inner_alias"]
    assert target == imported
    assert "shadowed_bare_call" not in extra

    [(target, extra)] = calls["inner_local"]
    assert target == imported
    assert "shadowed_bare_call" not in extra

    # The import binds the name only inside ``inner``: ``outer``'s own call
    # still reaches its parameter.
    [(target, extra)] = calls["outer"]
    assert target == "helper"
    assert extra["shadowed_bare_call"] == "value"


def test_built_graph_links_the_inner_call_to_the_import(tmp_path):
    util = _write(tmp_path / "util.py", "def helper():\n    return 1\n")
    _write(tmp_path / "main.py", _MAIN)
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        run_post_processing(store)
        rows = store._conn.execute(
            "SELECT source_qualified, target_qualified, confidence_tier "
            "FROM edges WHERE kind = 'CALLS'"
        ).fetchall()
    edges = {
        (row[0].rsplit("::", 1)[-1], row[1]): row[2] for row in rows
    }
    imported = f"{util.as_posix()}::helper"
    assert edges[("inner", imported)] == "EXTRACTED"
    assert edges[("inner_alias", imported)] == "EXTRACTED"
    assert edges[("inner_local", imported)] == "EXTRACTED"
    assert ("outer", imported) not in edges

    callers = query_graph("callers_of", imported, repo_root=str(tmp_path))
    assert callers["status"] == "ok"
    names = sorted(row["name"] for row in callers["results"])
    assert "inner" in names
    assert "inner_alias" in names
    assert "inner_local" in names
    assert "outer" not in names
