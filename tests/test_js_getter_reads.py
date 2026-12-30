"""Reading a JS/TS ``get`` accessor is a call to the getter (#1311).

``obj.isB`` runs ``get isB()``, but it is a member access, not a call
expression, so a getter read only through properties had no callers. Python
``@property`` reads were handled the same way in #1065.
"""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing

MODE = (
    "export class Mode {\n"
    "  private kind: 'a' | 'b' = 'a';\n"
    "  get isB(): boolean { return this.kind === 'b'; }\n"
    "  set isB(value: boolean) { this.kind = value ? 'b' : 'a'; }\n"
    "  static get fallback(): string { return 'a'; }\n"
    "  label(): string { return this.isB ? 'B' : 'A'; }\n"
    "}\n"
)


def _getter_calls(tmp_path: Path, source: str, name: str = "use.ts") -> list[tuple[str, str]]:
    """Parse *source* next to ``mode.ts``; return getter-read (caller, target) pairs."""
    (tmp_path / "mode.ts").write_text(MODE, encoding="utf-8")
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    _, edges = CodeParser(tmp_path).parse_file(path)
    root = tmp_path.resolve().as_posix() + "/"
    return sorted(
        (e.source.replace(root, ""), e.target.replace(root, ""))
        for e in edges
        if e.kind == "CALLS" and e.extra.get("js_getter_read")
    )


def test_this_read_in_the_declaring_class(tmp_path):
    assert _getter_calls(tmp_path, MODE, "mode.ts") == [
        ("mode.ts::Mode.label", "mode.ts::Mode.isB"),
    ]


@pytest.mark.parametrize(("source", "caller"), [
    (
        'import { Mode } from "./mode";\n'
        "export function render(m: Mode) { return m.isB ? 1 : 0; }\n",
        "use.ts::render",
    ),
    (
        'import { Mode } from "./mode";\n'
        "export function render(m?: Mode) { return m?.isB; }\n",
        "use.ts::render",
    ),
    (
        'import { Mode } from "./mode";\n'
        "export function render(input: unknown) {\n"
        "  const m: Mode = input as Mode;\n"
        "  return m.isB;\n"
        "}\n",
        "use.ts::render",
    ),
    (
        'import { Mode } from "./mode";\n'
        "export class View {\n"
        "  constructor(private mode: Mode) {}\n"
        "  show() { return this.mode.isB; }\n"
        "}\n",
        "use.ts::View.show",
    ),
    (
        'import { Mode } from "./mode";\n'
        "export const flag = new Mode().isB;\n",
        "use.ts",
    ),
    (
        'import { Mode as M } from "./mode";\n'
        "export function render(m: M) { return m.isB; }\n",
        "use.ts::render",
    ),
])
def test_typed_and_constructed_receivers(tmp_path, source, caller):
    assert _getter_calls(tmp_path, source) == [(caller, "mode.ts::Mode.isB")]


@pytest.mark.parametrize("name", ["use.js", "use.tsx"])
def test_other_dialects(tmp_path, name):
    source = (
        "export class Clock {\n"
        "  get now() { return 1; }\n"
        "  tick() { return this.now + 1; }\n"
        "}\n"
    )
    assert _getter_calls(tmp_path, source, name) == [
        (f"{name}::Clock.tick", f"{name}::Clock.now"),
    ]


@pytest.mark.parametrize("body", [
    # Writes go to the setter, not the getter.
    "m.isB = true;",
    "[m.isB] = [true];",
    "({ x: m.isB } = { x: true });",
    "delete (m as any).isB;",
    # Fields and methods are not getters; a method call is already a call.
    "m.label();",
    "(m as any).kind;",
    # A static getter is read on the class.
    "Mode.fallback;",
    # Nothing says what an untyped receiver holds.
    "(globalThis as any).m.isB;",
    # A type query is checked by the compiler, never run.
    "let b: typeof m.isB;",
])
def test_not_a_getter_read(tmp_path, body):
    source = (
        'import { Mode } from "./mode";\n'
        f"export function touch(m: Mode) {{ {body} }}\n"
    )
    assert _getter_calls(tmp_path, source) == []


@pytest.mark.parametrize("body", [
    # Each of these reads the old value before it writes a new one.
    "m.isB ||= true;",
    "m.isB &&= false;",
    "m.isB ??= true;",
])
def test_compound_assignment_reads_the_getter(tmp_path, body):
    source = (
        'import { Mode } from "./mode";\n'
        f"export function touch(m: Mode) {{ {body} }}\n"
    )
    assert _getter_calls(tmp_path, source) == [("use.ts::touch", "mode.ts::Mode.isB")]


@pytest.mark.parametrize("body", ["this.now += 1;", "this.now++;", "--this.now;"])
def test_update_of_this_reads_the_getter(tmp_path, body):
    source = (
        "export class Clock {\n"
        "  get now() { return 1; }\n"
        "  set now(value) {}\n"
        f"  tick() {{ {body} }}\n"
        "}\n"
    )
    assert _getter_calls(tmp_path, source, "use.js") == [
        ("use.js::Clock.tick", "use.js::Clock.now"),
    ]


def test_destructuring_default_is_a_read(tmp_path):
    source = (
        'import { Mode } from "./mode";\n'
        "export function pick(m: Mode, o: { b?: boolean }) {\n"
        "  const { b = m.isB } = o;\n"
        "  return b;\n"
        "}\n"
    )
    assert _getter_calls(tmp_path, source) == [("use.ts::pick", "mode.ts::Mode.isB")]


def test_untyped_receiver_stays_unresolved(tmp_path):
    source = "export function render(m) { return m.isB; }\n"
    assert _getter_calls(tmp_path, source, "use.js") == []


def test_this_inside_a_function_is_not_the_instance(tmp_path):
    source = (
        "export class Clock {\n"
        "  get now() { return 1; }\n"
        "  later() { return function () { return this.now; }; }\n"
        "  soon() { return () => this.now; }\n"
        "  static make() { return this.now; }\n"
        "}\n"
    )
    assert _getter_calls(tmp_path, source) == [("use.ts::Clock.soon", "use.ts::Clock.now")]


def test_this_in_an_object_method_or_static_block_is_not_the_instance(tmp_path):
    source = (
        "export class Clock {\n"
        "  get now() { return 1; }\n"
        "  static { this.now; }\n"
        "  wrap() { return { now: 2, read() { return this.now; } }; }\n"
        "  view() { return { get shown() { return this.now; } }; }\n"
        "}\n"
    )
    assert _getter_calls(tmp_path, source) == []


def test_this_is_the_nearest_class_around_it(tmp_path):
    # Each read is matched to the class around it while the walk goes down,
    # not by climbing back up from the read.
    source = (
        "export class Clock {\n"
        "  get now() { return 1; }\n"
        "  read = () => this.now;\n"
        "  static make = () => this.now;\n"
        "  build() {\n"
        "    class Inner {\n"
        "      get soon() { return 2; }\n"
        "      show() { return this.soon + this.now; }\n"
        "    }\n"
        "    const Anon = class { get now() { return 3; } run() { return this.now; } };\n"
        "    return [Inner, Anon, this.now];\n"
        "  }\n"
        "}\n"
    )
    path = tmp_path / "use.ts"
    path.write_text(source, encoding="utf-8")
    _, edges = CodeParser(tmp_path).parse_file(path)
    root = tmp_path.resolve().as_posix() + "/"
    assert sorted(
        (e.line, e.target.replace(root, ""))
        for e in edges
        if e.kind == "CALLS" and e.extra.get("js_getter_read")
    ) == [
        (3, "use.ts::Clock.now"),
        (8, "use.ts::Inner.soon"),
        (11, "use.ts::Clock.now"),
    ]


def test_clear_caches_forgets_getters_of_other_files(tmp_path):
    from code_review_graph import parser as parser_module

    parser = CodeParser(tmp_path)
    (tmp_path / "mode.ts").write_text(MODE, encoding="utf-8")
    assert parser._js_file_class_getters(str(tmp_path / "mode.ts")) == {
        "Mode": frozenset({"isB"}),
    }
    assert parser_module._JS_CLASS_GETTERS_CACHE
    parser.clear_caches(release_memory=False)
    assert not parser_module._JS_CLASS_GETTERS_CACHE


def test_dead_branch_is_not_a_read(tmp_path):
    source = (
        "export class Clock {\n"
        "  get now() { return 1; }\n"
        "  tick() { if (false) { return this.now; } return 0; }\n"
        "}\n"
    )
    assert _getter_calls(tmp_path, source) == []


def test_callers_of_getter_after_build(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    (tmp_path / ".git").mkdir()
    # A getter without a setter: a ``set`` accessor of the same name is a
    # second definition of ``Mode.isB``, which the store keeps apart as a
    # collision (#585).
    (tmp_path / "mode.ts").write_text(
        "export class Mode {\n"
        "  private kind = 'a';\n"
        "  get isB(): boolean { return this.kind === 'b'; }\n"
        "  label(): string { return this.isB ? 'B' : 'A'; }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "use.ts").write_text(
        'import { Mode } from "./mode";\n'
        "export function render(m: Mode) { return m.isB ? 1 : 0; }\n",
        encoding="utf-8",
    )
    store = GraphStore(tmp_path / "graph.db")
    try:
        full_build(tmp_path, store)
        run_post_processing(store)
        getter = f"{tmp_path.resolve().as_posix()}/mode.ts::Mode.isB"
        callers = {
            edge.source_qualified.rsplit("/", 1)[-1]
            for edge in store.get_edges_by_target(getter)
            if edge.kind == "CALLS"
        }
        assert callers == {"mode.ts::Mode.label", "use.ts::render"}
    finally:
        store.close()
