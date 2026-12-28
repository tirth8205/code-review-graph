"""Bare calls on shadowed parameters or locals do not link to imports or outer defs.

Issue #1355: in Python and TypeScript/JavaScript, calling a parameter or local
variable that shares its name with an imported function (or same-file function)
must stay unresolved as a bare name instead of linking to the shadowed target.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph.parser import CodeParser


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
