"""JS/TS ``new X()`` produces a CALLS edge to the class it constructs."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.refactor import find_dead_code

LIB = (
    "export class Mailer { send() {} }\n"
    "export class Box<T> {}\n"
    "export default class Main {}\n"
    "export const config = {};\n"
)


def _calls(tmp_path: Path, source: str, name: str = "use.ts") -> list[tuple[str, str]]:
    """Parse *source* next to ``lib.ts``; return (caller, target) without the root."""
    (tmp_path / "lib.ts").write_text(LIB, encoding="utf-8")
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    _, edges = CodeParser(tmp_path).parse_file(path)
    root = tmp_path.resolve().as_posix() + "/"
    return [
        (e.source.replace(root, ""), e.target.replace(root, ""))
        for e in edges if e.kind == "CALLS"
    ]


@pytest.fixture()
def build(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    (tmp_path / ".git").mkdir()
    stores = []

    def _build(files: dict[str, str]) -> GraphStore:
        for name, text in files.items():
            (tmp_path / name).write_text(text, encoding="utf-8")
        store = GraphStore(tmp_path / "graph.db")
        stores.append(store)
        full_build(tmp_path, store)
        run_post_processing(store)
        return store

    yield _build
    for store in stores:
        store.close()


@pytest.mark.parametrize(("imports", "expression", "target"), [
    ('import { Mailer } from "./lib";', "new Mailer()", "lib.ts::Mailer"),
    ('import { Mailer } from "./lib";', "new Mailer", "lib.ts::Mailer"),
    ('import { Mailer as M } from "./lib";', "new M()", "lib.ts::Mailer"),
    ('import { Box } from "./lib";', "new Box<number>()", "lib.ts::Box"),
    ('import Main from "./lib";', "new Main()", "lib.ts::Main"),
    ('import * as lib from "./lib";', "new lib.Mailer()", "lib.ts::Mailer"),
    ("class Local {}", "new Local()", "use.ts::Local"),
])
def test_construction_names_the_class(tmp_path, imports, expression, target):
    source = f"{imports}\nexport function make() {{ return {expression}; }}\n"
    assert _calls(tmp_path, source) == [("use.ts::make", target)]


@pytest.mark.parametrize("name", ["use.js", "use.ts", "use.tsx"])
def test_every_dialect(tmp_path, name):
    source = 'import { Mailer } from "./lib";\nexport function f() { throw new Mailer(); }\n'
    assert _calls(tmp_path, source, name) == [(f"{name}::f", "lib.ts::Mailer")]


def test_vue_script(tmp_path):
    source = (
        '<script lang="ts">\nimport { Mailer } from "./lib";\n'
        "export function f() { return new Mailer(); }\n</script>\n"
    )
    assert ("use.vue::f", "lib.ts::Mailer") in _calls(tmp_path, source, "use.vue")


def test_commonjs_construction(tmp_path):
    (tmp_path / "cjs.js").write_text(
        "class Legacy {}\nmodule.exports = { Legacy };\n", encoding="utf-8",
    )
    calls = _calls(tmp_path, (
        "const { Legacy } = require('./cjs');\n"
        "function a() { return new Legacy(); }\n"
    ), "use.js")
    assert ("use.js::a", "cjs.js::Legacy") in calls


def test_module_scope_construction_belongs_to_the_file(tmp_path):
    source = 'import { Mailer } from "./lib";\nexport const mailer = new Mailer();\n'
    assert _calls(tmp_path, source) == [("use.ts", "lib.ts::Mailer")]


def test_calls_inside_and_after_a_construction_are_kept(tmp_path):
    calls = _calls(tmp_path, (
        'import { Mailer } from "./lib";\n'
        "function opts() {}\n"
        "export function f() { return new Mailer(opts()).send(); }\n"
    ))
    assert sorted(calls) == [
        ("use.ts::f", "lib.ts::Mailer"),
        ("use.ts::f", "lib.ts::Mailer.send"),
        ("use.ts::f", "use.ts::opts"),
    ]


@pytest.mark.parametrize("expression", [
    "new Map()", 'new URL("x")', 'new Error("x")', "new Date()",  # the runtime's own
    "new x.Mailer()", "new this.Mailer()", "new x.y.Mailer()",  # unknown object
    "new pkg.Mailer()", "new lib.Missing()",  # not a class of this repository
    "new (class {})()", "new (pick())()",
])
def test_construction_without_a_known_class_adds_no_call(tmp_path, expression):
    source = (
        'import * as pkg from "pkg";\nimport * as lib from "./lib";\n'
        f"export function f(x: any, pick: any) {{ return {expression}; }}\n"
    )
    assert [target for _, target in _calls(tmp_path, source) if target != "pick"] == []


def test_a_builtin_name_links_only_when_the_file_binds_it(build, tmp_path):
    store = build({
        "own.ts": "export class Map {}\n",
        "imports.ts": 'import { Map } from "./own";\nexport function yes() { new Map(); }\n',
        "declares.ts": "class Map {}\nexport function local() { new Map(); }\n",
        "global.ts": "export function no() { new Map(); }\n",
    })
    root = tmp_path.resolve().as_posix()
    callers = {
        e.source_qualified for e in store.get_edges_by_target(f"{root}/own.ts::Map")
        if e.kind == "CALLS"
    }
    assert callers == {f"{root}/imports.ts::yes"}


def test_constructed_class_has_a_caller_and_a_test_and_is_not_dead(build, tmp_path):
    store = build({
        "lib.ts": "export class Mailer {}\nexport class Unused {}\n",
        "use.ts": 'import { Mailer } from "./lib";\nexport function f() { new Mailer(); }\n',
        "lib.test.ts": (
            'import { Mailer } from "./lib";\ntest("makes", () => { new Mailer(); });\n'
        ),
    })
    root = tmp_path.resolve().as_posix()
    mailer = f"{root}/lib.ts::Mailer"
    assert f"{root}/use.ts::f" in {
        e.source_qualified for e in store.get_edges_by_target(mailer) if e.kind == "CALLS"
    }
    assert [
        e.target_qualified for e in store.get_edges_by_source(mailer) if e.kind == "TESTED_BY"
    ] == [f"{root}/lib.test.ts::test:makes@L2"]
    dead = {item["name"] for item in find_dead_code(store)}
    assert "Mailer" not in dead
    assert "Unused" in dead


def test_an_update_to_the_module_alone_matches_a_rebuild(build, tmp_path):
    """``new lib.X()`` links only while lib.ts has ``X``, so an update that
    re-reads lib.ts alone must leave the same calls as a full build."""
    use = (
        'import * as lib from "./lib";\n'
        "export function f() { return [new lib.Mailer(), new lib.Gone()]; }\n"
    )
    store = build({"lib.ts": "export class Mailer {}\nexport class Gone {}\n", "use.ts": use})
    root = tmp_path.resolve().as_posix() + "/"

    def calls(graph: GraphStore) -> list[tuple[str, str]]:
        return sorted(
            (e.source_qualified.replace(root, ""), e.target_qualified.replace(root, ""))
            for e in graph.get_all_edges() if e.kind == "CALLS"
        )

    assert calls(store) == [("use.ts::f", "lib.ts::Gone"), ("use.ts::f", "lib.ts::Mailer")]

    (tmp_path / "lib.ts").write_text("export class Mailer {}\n", encoding="utf-8")
    incremental_update(tmp_path, store, changed_files=["lib.ts"])
    run_post_processing(store)

    rebuilt = GraphStore(tmp_path / "rebuilt.db")
    try:
        full_build(tmp_path, rebuilt)
        run_post_processing(rebuilt)
        assert calls(store) == calls(rebuilt) == [("use.ts::f", "lib.ts::Mailer")]
    finally:
        rebuilt.close()
