"""JS/TS ``new ns.X()`` links to a module's ``X`` only when ``ns`` is the module.

Regression tests for PR #1256. ``import { Foo }`` and ``import Main`` bind one
export of the module, not the module itself, so ``new Foo.Bar()`` builds
whatever ``Foo`` holds as ``Bar`` (a static class, for instance), not the
module's own top-level ``Bar``. Only ``import * as ns`` and
``const ns = require(...)`` bind the module.

A name the file declares only as a type (``type Response = ...``,
``interface Headers {}``) cannot be constructed either, so ``new Response()``
still means the runtime's class and adds no call.
"""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.refactor import find_dead_code

LIB = (
    "export class Foo { static Bar = class {}; }\n"
    "export class Bar {}\n"
    "export default class Main { static Bar = class {}; }\n"
)


def _targets(tmp_path: Path, source: str, name: str = "use.ts") -> list[str]:
    """Parse *source* next to ``lib.ts`` and ``cjs.js``; return the classes it calls."""
    (tmp_path / "lib.ts").write_text(LIB, encoding="utf-8")
    (tmp_path / "cjs.js").write_text(
        "class Bar {}\nmodule.exports = { Bar };\n", encoding="utf-8",
    )
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    _, edges = CodeParser(tmp_path).parse_file(path)
    root = tmp_path.resolve().as_posix() + "/"
    return [
        e.target.replace(root, "") for e in edges
        if e.kind == "CALLS" and e.target != "require"
    ]


@pytest.mark.parametrize(("imports", "expression"), [
    ('import { Foo } from "./lib";', "new Foo.Bar()"),
    ('import { Foo as F } from "./lib";', "new F.Bar()"),
    ('import Main from "./lib";', "new Main.Bar()"),
    ('import Main, { Foo } from "./lib";', "new Main.Bar()"),
])
def test_a_named_or_default_import_is_not_the_module(tmp_path, imports, expression):
    source = f"{imports}\nexport function make() {{ return {expression}; }}\n"
    assert _targets(tmp_path, source) == []


@pytest.mark.parametrize(("imports", "expression", "name", "target"), [
    ('import * as lib from "./lib";', "new lib.Bar()", "use.ts", "lib.ts::Bar"),
    ('import Main, * as lib from "./lib";', "new lib.Bar()", "use.ts", "lib.ts::Bar"),
    ('const lib = require("./cjs");', "new lib.Bar()", "use.js", "cjs.js::Bar"),
])
def test_a_namespace_import_is_the_module(tmp_path, imports, expression, name, target):
    source = f"{imports}\nfunction make() {{ return {expression}; }}\n"
    assert _targets(tmp_path, source, name) == [target]


@pytest.mark.parametrize("declaration", [
    "type Response = { ok: boolean };",
    "export type Response = { ok: boolean };",
    "interface Response { ok: boolean }",
    "export interface Response { ok: boolean }",
])
def test_a_type_of_a_builtin_name_is_not_constructed(tmp_path, declaration):
    source = f"{declaration}\nexport function f() {{ return new Response(); }}\n"
    assert _targets(tmp_path, source) == []


@pytest.mark.parametrize("declarations", [
    "interface Map { size: number }\nclass Map {}",
    "export type Map = { size: number };\nexport const Map = class {};",
])
def test_a_value_beside_a_type_of_the_same_name_is_constructed(tmp_path, declarations):
    source = f"{declarations}\nexport function f() {{ return new Map(); }}\n"
    assert _targets(tmp_path, source) == ["use.ts::Map"]


def test_a_class_reached_through_a_named_import_stays_dead(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    (tmp_path / ".git").mkdir()
    (tmp_path / "lib.ts").write_text(LIB, encoding="utf-8")
    (tmp_path / "use.ts").write_text(
        'import { Foo } from "./lib";\nimport Main from "./lib";\n'
        "export function make() { return [new Foo.Bar(), new Main.Bar(), new Foo()]; }\n",
        encoding="utf-8",
    )
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(tmp_path, store)
        run_post_processing(store)
        root = tmp_path.resolve().as_posix()
        assert [
            e for e in store.get_edges_by_target(f"{root}/lib.ts::Bar") if e.kind == "CALLS"
        ] == []
        dead = {item["name"] for item in find_dead_code(store)}
        assert "Bar" in dead
        assert "Foo" not in dead
    finally:
        store.close()
