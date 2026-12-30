"""A JS/TS default value that calls a parameter calls the parameter, not the import.

From review of promotion PR #1403. A default value runs where the function's
parameters are bound, so ``function use(skip, value = skip()) {}`` calls the
parameter ``skip`` even when an imported ``skip`` exists. The body's own
declarations are not bound there yet, so a ``var`` or function of that name in
the body must not hide the import from a default value.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph

_LIB = 'export function skip(): string { return "lib.skip"; }\n'


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _calls_by_func(path: Path) -> dict[str, list[str]]:
    _, edges = CodeParser().parse_file(path)
    out: dict[str, list[str]] = {}
    for edge in edges:
        if edge.kind == "CALLS":
            out.setdefault(edge.source.rsplit("::", 1)[-1], []).append(edge.target)
    return out


def test_a_default_value_calls_the_parameter(tmp_path):
    _write(tmp_path / "lib.ts", _LIB)
    use = _write(
        tmp_path / "use.js",
        'import { skip } from "./lib";\n'
        "function use(skip, value = skip()) { return value; }\n"
        "function later(value = skip(), skip) { return value; }\n"
        "const arrow = (skip, value = skip()) => value;\n"
        "function nested(skip, cb = () => skip()) { return cb; }\n"
        "class K { m(skip, v = skip()) { return v; } }\n"
        "function outer(skip) {\n"
        "  function inner(v = skip()) { return v; }\n"
        "  return inner;\n"
        "}\n",
    )
    use_ts = _write(
        tmp_path / "use2.ts",
        'import { skip } from "./lib";\n'
        "export function useTs(skip: () => string, value: string = skip()): string {\n"
        "  return value;\n"
        "}\n",
    )
    calls = _calls_by_func(use)
    for name in ("use", "later", "arrow", "nested", "K.m", "inner"):
        assert calls[name] == ["skip"], name
    assert _calls_by_func(use_ts)["useTs"] == ["skip"]


def test_a_default_value_does_not_see_the_body_declarations(tmp_path):
    lib = _write(tmp_path / "lib.ts", _LIB)
    use = _write(
        tmp_path / "use.js",
        'import { skip } from "./lib";\n'
        "function bodyVar(value = skip()) { var skip = () => 1; return value; }\n"
        "function bodyFn(value = skip()) { function skip() { return 1; } return value; }\n"
        "function plain(value = skip()) { return value; }\n",
    )
    imported = f"{lib.as_posix()}::skip"
    calls = _calls_by_func(use)
    assert calls["bodyVar"] == [imported]
    assert calls["bodyFn"] == [imported]
    assert calls["plain"] == [imported]


def test_built_graph_keeps_a_default_value_call_off_the_import(tmp_path):
    lib = _write(tmp_path / "lib.ts", _LIB)
    _write(
        tmp_path / "use.ts",
        'import { skip } from "./lib";\n'
        "export function useTs(skip: () => string, value: string = skip()): string {\n"
        "  return value;\n"
        "}\n"
        "export function plainTs(value: string = skip()): string { return value; }\n",
    )
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        run_post_processing(store)
        rows = store._conn.execute(
            "SELECT source_qualified, target_qualified, line, confidence_tier, extra "
            "FROM edges WHERE kind = 'CALLS'"
        ).fetchall()
    edges = {
        (row[0].rsplit("::", 1)[-1], row[2]): (row[1], row[3], json.loads(row[4] or "{}"))
        for row in rows
    }

    target, tier, extra = edges[("useTs", 2)]
    assert (target, tier) == ("skip", "UNRESOLVED")
    assert extra["shadowed_bare_call"] == "value"
    assert extra["unresolved_targets"] == []
    assert edges[("plainTs", 5)][:2] == (f"{lib.as_posix()}::skip", "EXTRACTED")

    callers = query_graph("callers_of", f"{lib.as_posix()}::skip", repo_root=str(tmp_path))
    assert callers["status"] == "ok"
    assert [row["name"] for row in callers["results"]] == ["plainTs"]
