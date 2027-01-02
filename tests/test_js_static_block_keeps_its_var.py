"""A ``var`` in a class static block belongs to that block, not to the function.

``function use() { class K { static { var skip = 1; } } return skip(); }`` calls
the imported ``skip``: a static block is a ``var`` scope of its own, as a
function body is. The walk that hoists a function's ``var`` names went into the
block, and the call lost its link to the import.

From the second review of promotion PR #1403.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph

_LIB = "export function skip() { return 1; }\n"
_IMPORT = 'import { skip } from "./lib";\n'


def _skip_calls(root: Path, name: str, body: str) -> list[str]:
    """Targets of the calls to ``skip`` in file *name*, relative to *root*."""
    (root / "lib.ts").write_text(_LIB, encoding="utf-8")
    (root / name).write_text(_IMPORT + body, encoding="utf-8")
    _, edges = CodeParser().parse_file(root / name)
    return [
        edge.target.removeprefix(f"{root.resolve().as_posix()}/")
        for edge in edges
        if edge.kind == "CALLS" and edge.target.endswith("skip")
    ]


@pytest.mark.parametrize("name", ["use.js", "use.ts", "use.tsx"])
@pytest.mark.parametrize(
    "inner",
    [
        pytest.param("class K { static { var skip = 1; } }", id="class declaration"),
        pytest.param("const K = class { static { var skip = 1; } };", id="class expression"),
        pytest.param("class K { static { if (K) { var skip = () => 1; } } }", id="nested block"),
        pytest.param("class K { f = () => { var skip = 1; return skip; }; }", id="field value"),
        pytest.param("for (const skip of [1]) {}", id="loop variable of the loop only"),
        pytest.param(
            "class K { [(() => { var skip = 1; return 'k'; })()]() {} }", id="computed key",
        ),
    ],
)
def test_the_function_still_calls_the_import(tmp_path, name, inner):
    body = f"function use() {{ {inner} return skip(); }}\n"

    assert _skip_calls(tmp_path, name, body) == ["lib.ts::skip"]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "class K { static { if (K) { var skip = () => 1; } skip(); } }\n", id="top level",
        ),
        pytest.param(
            "function use() { class K { static { if (K) { var skip = () => 1; } skip(); } } }\n",
            id="in a function",
        ),
        pytest.param(
            "class K { static { for (var skip of [() => 1]) {} skip(); } }\n", id="loop variable",
        ),
        pytest.param(
            "function use() { for (var [skip] of [[() => 1]]) {} skip(); }\n",
            id="loop variable of a function",
        ),
        pytest.param(
            "function use() { var skip = () => 1; class K { static { skip(); } } }\n",
            id="bound by the function around it",
        ),
    ],
)
def test_a_call_in_the_block_sees_the_var(tmp_path, body):
    assert _skip_calls(tmp_path, "use.ts", body) == ["skip"]


def test_built_graph_keeps_the_caller_of_the_import(tmp_path):
    (tmp_path / "lib.ts").write_text(_LIB, encoding="utf-8")
    (tmp_path / "use.ts").write_text(
        f"{_IMPORT}export function use() {{\n"
        "  class K { static { var skip = 1; } }\n"
        "  return skip();\n"
        "}\n",
        encoding="utf-8",
    )
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        run_post_processing(store)

    lib = f"{(tmp_path / 'lib.ts').resolve().as_posix()}::skip"
    callers = query_graph("callers_of", lib, repo_root=str(tmp_path))
    assert callers["status"] == "ok"
    assert [row["name"] for row in callers["results"]] == ["use"]
