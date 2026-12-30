"""Finding JS/TS getter reads takes time in step with the size of the file.

The walk that finds getter reads used to climb from each ``this.x`` read (and
each typed read with a target) back to the root twice: once to find the class
``this`` belongs to and once to look for a dead ``if (false)`` branch. In
tree-sitter each step up costs time in step with the depth, so a long chained
expression such as ``this.a + this.b + ...`` took time in step with the cube
of its length, even in a class with no getters. A file of 2,000 terms took
over a minute to parse, and one of 6,000 did not finish in ten minutes.

The walk now carries the class of ``this``, the dead-branch state and the
parent down the tree, and stops at ``_MAX_AST_DEPTH`` as the other walks do.

Added in PR #1312.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import code_review_graph
from code_review_graph.parser import CodeParser

# Each file below parses in well under a second. The limit is wide so a slow
# CI machine never trips it; the old walk took many minutes on these.
_LIMIT_SECONDS = 60
_TERMS = 3000


def _chain(term: str) -> str:
    return " + ".join([term] * _TERMS)


def _template() -> str:
    fields = "".join(f"  f{i} = {i};\n" for i in range(400))
    parts = []
    for i in range(400):
        parts += [f"'<td>{i}</td>'", f"this.f{i}"]
    render = "  render() {\n    return " + " +\n      ".join(parts) + ";\n  }\n"
    return "class Row {\n" + fields + render + "}\n"


_LONG_FILES = {
    "field_chain.ts": "class A {\n  y = 1;\n  m() { return " + _chain("this.y") + "; }\n}\n",
    "getter_chain.ts": (
        "class A {\n  get x() { return 1; }\n  m() { return " + _chain("this.x") + "; }\n}\n"
    ),
    "typed_chain.ts": (
        "class A { get x() { return 1; } }\n"
        "function f(m: A) { return " + _chain("m.x") + "; }\n"
    ),
    "template.ts": _template(),
}

_PARSE_SCRIPT = r"""
import json
import sys
from pathlib import Path
from code_review_graph.parser import CodeParser

root = Path(sys.argv[1])
parser = CodeParser(root)
counts = {}
for path in sorted(root.glob("*.ts")):
    _, edges = parser.parse_file(path)
    counts[path.name] = sum(1 for e in edges if e.extra.get("js_getter_read"))
print(json.dumps(counts))
"""


def _child_env() -> dict[str, str]:
    package_root = str(Path(code_review_graph.__file__).resolve().parent.parent)
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("CRG_DATA_DIR", "CRG_REPO_ROOT", "CRG_PARSE_EXECUTOR")
    }
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (package_root, env.get("PYTHONPATH", "")) if p
    )
    return env


def test_long_chained_expressions_parse_quickly(tmp_path: Path) -> None:
    for name, source in _LONG_FILES.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    # A child process, so a slow walk fails this test instead of stalling the suite.
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _PARSE_SCRIPT, str(tmp_path)],
            capture_output=True, text=True, timeout=_LIMIT_SECONDS,
            cwd=str(tmp_path), env=_child_env(), stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"parsing the long chained expressions took over {_LIMIT_SECONDS}s")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    counts = json.loads(proc.stdout.strip().splitlines()[-1])
    # No getters, no edges.
    assert counts["field_chain.ts"] == 0
    assert counts["template.ts"] == 0
    # The reads near the top of the chain are still found.
    assert counts["getter_chain.ts"] > 0
    assert counts["typed_chain.ts"] > 0


def _getter_calls(tmp_path: Path, source: str) -> list[tuple[str, str]]:
    path = tmp_path / "use.ts"
    path.write_text(source, encoding="utf-8")
    _, edges = CodeParser(tmp_path).parse_file(path)
    root = tmp_path.resolve().as_posix() + "/"
    return [
        (e.source.replace(root, ""), e.target.replace(root, ""))
        for e in edges
        if e.kind == "CALLS" and e.extra.get("js_getter_read")
    ]


def _nested(depth: int) -> str:
    return (
        "export class Clock {\n"
        "  get now() { return 1; }\n"
        f"  tick() {{ return {'(' * depth}this.now{')' * depth}; }}\n"
        "}\n"
    )


def test_walk_stops_at_the_depth_limit(tmp_path: Path) -> None:
    shallow = _getter_calls(tmp_path, _nested(10))
    assert shallow == [("use.ts::Clock.tick", "use.ts::Clock.now")]
    # Deeper than ``_MAX_AST_DEPTH``, where the other walks stop too.
    assert _getter_calls(tmp_path, _nested(CodeParser._MAX_AST_DEPTH + 20)) == []


def test_each_read_names_its_own_method_in_a_large_class(tmp_path: Path) -> None:
    # One lookup per line used to scan every function in the file.
    methods = "".join(f"  m{i}() {{ return this.now; }}\n" for i in range(3000))
    source = "export class Clock {\n  get now() { return 1; }\n" + methods + "}\n"
    calls = _getter_calls(tmp_path, source)
    assert sorted(calls) == sorted(
        (f"use.ts::Clock.m{i}", "use.ts::Clock.now") for i in range(3000)
    )
