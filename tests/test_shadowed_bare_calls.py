"""Bare calls on shadowed parameters or locals do not link to imports or outer defs.

Issue #1355, PR #1357: in Python and TypeScript/JavaScript, calling a parameter
or local variable that shares its name with an imported function (or same-file
function) must stay unresolved as a bare name instead of linking to the
shadowed target, in the built graph as well as in the parser's output. A
nested function or class of that name is the target instead of the import.
"""

from __future__ import annotations

import json
from pathlib import Path

from code_review_graph import parser as parser_module
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _calls_by_func(path: Path) -> dict[str, list[str]]:
    _, edges = CodeParser().parse_file(path)
    out: dict[str, list[str]] = {}
    for edge in edges:
        if edge.kind == "CALLS":
            src = edge.source.rsplit("::", 1)[-1]
            out.setdefault(src, []).append(edge.target)
    return out


def test_python_parameter_and_local_shadow_imported_function(tmp_path):
    util = _write(tmp_path / "util.py", 'def helper():\n    return "util.helper"\n')
    main = _write(
        tmp_path / "main.py",
        "from util import helper\n"
        "\n"
        "def by_param(helper):\n"
        "    return helper()\n"
        "\n"
        "def by_local(fn):\n"
        "    helper = fn\n"
        "    return helper()\n"
        "\n"
        "def by_import():\n"
        "    return helper()\n"
        "\n"
        "def by_default(helper=helper()):\n"
        "    return helper()\n"
        "\n"
        "def by_global():\n"
        "    global helper\n"
        "    helper = lambda: 1\n"
        "    return helper()\n",
    )
    imported_target = f"{util.as_posix()}::helper"
    calls = _calls_by_func(main)
    assert calls["by_param"] == ["helper"]
    assert calls["by_local"] == ["helper"]
    assert calls["by_import"] == [imported_target]
    assert calls["by_default"] == [imported_target, "helper"]
    assert calls["by_global"] == [imported_target]


def test_python_nested_and_comprehension_bindings(tmp_path):
    util = _write(tmp_path / "util.py", "def helper():\n    return 1\n")
    main = _write(
        tmp_path / "main.py",
        "from util import helper\n"
        "\n"
        "def outer(helper):\n"
        "    def inner():\n"
        "        return helper()\n"
        "    return inner\n"
        "\n"
        "def with_comp(items):\n"
        "    _ = [helper for helper in items]\n"
        "    return helper()\n"
        "\n"
        "def inside_comp(items):\n"
        "    return [helper() for helper in items]\n"
        "\n"
        "def with_lambda():\n"
        "    return lambda helper: helper()\n",
    )
    imported_target = f"{util.as_posix()}::helper"
    calls = _calls_by_func(main)
    assert calls["inner"] == ["helper"]
    assert calls["with_comp"] == [imported_target]
    assert calls["inside_comp"] == ["helper"]
    assert calls["with_lambda"] == ["helper"]


def test_typescript_parameter_and_local_shadow_imported_function(tmp_path):
    lib = _write(
        tmp_path / "lib.ts",
        'export function skip(): string { return "lib.skip"; }\n',
    )
    use = _write(
        tmp_path / "use.ts",
        'import { skip } from "./lib";\n'
        "export function byParam(skip: () => string): string { return skip(); }\n"
        "export function byLocal(): string {\n"
        '  const skip = (): string => "local skip";\n'
        "  return skip();\n"
        "}\n"
        "export function byImport(): string { return skip(); }\n"
        "export function byArrow(): () => string {\n"
        "  const fn = (skip: () => string) => skip();\n"
        "  return () => fn(skip);\n"
        "}\n"
        "export function byDestructured(opts: { skip: () => string }): string {\n"
        "  const { skip } = opts;\n"
        "  return skip();\n"
        "}\n"
        "export function bySingleParamArrow() {\n"
        "  return skip => skip();\n"
        "}\n"
        "export function byHoistedVar(flag: boolean): string {\n"
        "  if (flag) { var skip = (): string => 'v'; }\n"
        "  return skip();\n"
        "}\n",
    )
    imported_target = f"{lib.as_posix()}::skip"
    calls = _calls_by_func(use)
    assert calls["byParam"] == ["skip"]
    assert calls["byLocal"] == ["skip"]
    assert calls["byImport"] == [imported_target]
    assert calls["fn"] == ["skip"]
    assert calls["byArrow"] == [f"{use.as_posix()}::fn"]
    assert calls["byDestructured"] == ["skip"]
    assert calls["bySingleParamArrow"] == ["skip"]
    assert calls["byHoistedVar"] == ["skip"]


def test_javascript_local_shadows_same_file_function(tmp_path):
    client = _write(
        tmp_path / "client.js",
        "function serialize(data) { return JSON.stringify(data); }\n"
        "function send(data, opts) {\n"
        "  const serialize = opts.serialize;\n"
        "  if (serialize) return serialize(data);\n"
        "  return '';\n"
        "}\n"
        "function sendDefault(data) {\n"
        "  return serialize(data);\n"
        "}\n",
    )
    calls = _calls_by_func(client)
    assert calls["send"] == ["serialize"]
    assert calls["sendDefault"] == [f"{client.as_posix()}::serialize"]


def _build(root: Path) -> dict[tuple[str, int], tuple[str, str, dict]]:
    """Build *root* as the CLI does; map (caller, line) to (target, tier, extra)."""
    graph_dir = root / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(root, store)["errors"] == []
        run_post_processing(store)
        rows = store._conn.execute(
            "SELECT source_qualified, target_qualified, line, confidence_tier, extra "
            "FROM edges WHERE kind = 'CALLS'"
        ).fetchall()
    return {
        (row[0].rsplit("::", 1)[-1], row[2]): (row[1], row[3], json.loads(row[4] or "{}"))
        for row in rows
    }


def test_built_graph_keeps_issue_1355_calls_off_the_import(tmp_path):
    util = _write(tmp_path / "util.py", 'def helper():\n    return "util.helper"\n')
    _write(
        tmp_path / "main.py",
        "from util import helper\n"
        "\n"
        "\n"
        "def by_param(helper):\n"
        "    return helper()\n"
        "\n"
        "\n"
        "def by_local(fn):\n"
        "    helper = fn\n"
        "    return helper()\n"
        "\n"
        "\n"
        "def by_import():\n"
        "    return helper()\n",
    )
    lib = _write(tmp_path / "lib.ts", "export function skip(): string { return 'lib.skip'; }\n")
    use = _write(
        tmp_path / "use.ts",
        "import { skip } from './lib';\n"
        "export function byParam(skip: () => string): string { return skip(); }\n"
        "export function byLocal(): string {\n"
        "  const skip = (): string => 'local skip';\n"
        "  return skip();\n"
        "}\n"
        "export function byImport(): string { return skip(); }\n",
    )
    edges = _build(tmp_path)

    for key in (("by_param", 5), ("by_local", 10), ("byParam", 2)):
        target, tier, extra = edges[key]
        assert "::" not in target
        assert tier == "UNRESOLVED"
        assert extra["unresolved_targets"] == []
    assert edges[("by_import", 14)][:2] == (f"{util.as_posix()}::helper", "EXTRACTED")
    assert edges[("byImport", 7)][:2] == (f"{lib.as_posix()}::skip", "EXTRACTED")
    # The local arrow function has a node of its own, and it is the target.
    assert edges[("byLocal", 5)][:2] == (f"{use.as_posix()}::skip", "INFERRED")

    callers = query_graph("callers_of", f"{util.as_posix()}::helper", repo_root=str(tmp_path))
    assert callers["status"] == "ok"
    assert [row["name"] for row in callers["results"]] == ["by_import"]
    callers = query_graph("callers_of", f"{lib.as_posix()}::skip", repo_root=str(tmp_path))
    assert [row["name"] for row in callers["results"]] == ["byImport"]


def test_nested_definition_takes_the_call_from_the_import(tmp_path):
    _write(tmp_path / "util.py", "def helper():\n    return 1\n")
    main = _write(
        tmp_path / "main.py",
        "from util import helper\n"
        "\n"
        "def outer():\n"
        "    def helper():\n"
        "        return 2\n"
        "    return helper()\n"
        "\n"
        "def from_comp(items):\n"
        "    return [x for helper in helper() for x in helper]\n",
    )
    edges = _build(tmp_path)
    target, tier, extra = edges[("outer", 6)]
    assert (target, tier) == (f"{main.as_posix()}::helper", "INFERRED")
    assert extra["shadowed_bare_call"] == "definition"
    # A comprehension's first iterable runs in the enclosing scope.
    assert edges[("from_comp", 9)][0].endswith("util.py::helper")


def test_each_scope_is_read_once_per_file(tmp_path, monkeypatch):
    _write(tmp_path / "util.py", "def helper():\n    return 1\n")
    calls = "".join(f"    x{i} = helper()\n" for i in range(200))
    main = _write(
        tmp_path / "main.py",
        "from util import helper\n\ndef big(helper):\n" + calls,
    )
    reads = []
    original = parser_module.CodeParser._py_scope_local_bindings

    def counting(*args):
        reads.append(args[0].start_byte)
        return original(*args)

    monkeypatch.setattr(
        parser_module.CodeParser, "_py_scope_local_bindings", staticmethod(counting),
    )
    _, edges = CodeParser().parse_file(main)
    shadowed = [e for e in edges if e.kind == "CALLS" and e.extra.get("shadowed_bare_call")]
    assert len(shadowed) == 200
    assert len(reads) == 1


def test_a_deeply_nested_pattern_does_not_drop_the_file(tmp_path):
    # A pattern 2,000 levels deep must not raise RecursionError: that would
    # drop every function in the file from the graph.
    depth = 2000
    util = _write(tmp_path / "util.py", "def helper():\n    return 1\n")
    _write(
        tmp_path / "main.py",
        "from util import helper\n"
        "\n"
        "def f(x):\n"
        "    " + "(" * depth + "helper" + ",)" * depth + " = x\n"
        "    return helper()\n"
        "\n"
        "def g():\n"
        "    return helper()\n",
    )
    lib = _write(tmp_path / "lib.ts", "export function skip(): string { return 'x'; }\n")
    _write(
        tmp_path / "use.ts",
        "import { skip } from './lib';\n"
        "export function f(x: any) {\n"
        "  const " + "[" * depth + "skip" + "]" * depth + " = x;\n"
        "  return skip();\n"
        "}\n"
        "export function g() { return skip(); }\n",
    )
    edges = _build(tmp_path)

    assert edges[("f", 5)][:2] == ("helper", "UNRESOLVED")
    assert edges[("g", 8)][:2] == (f"{util.as_posix()}::helper", "EXTRACTED")
    assert edges[("f", 4)][:2] == ("skip", "UNRESOLVED")
    assert edges[("g", 6)][:2] == (f"{lib.as_posix()}::skip", "EXTRACTED")
