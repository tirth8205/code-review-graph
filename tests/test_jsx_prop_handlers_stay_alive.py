"""Functions passed as JSX prop values stay alive across files, languages and updates.

PR #1237 (issue #1235) emits a ``REFERENCES`` edge for ``onClick={handleSave}``.
These tests pin the shapes its own tests leave out: a handler imported from
another file, plain JavaScript files, a class component's ``render``, a prop
inside JSX that is itself a prop value, JSX at module scope, and an
incremental update that removes the prop and then puts it back.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.refactor import find_dead_code


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _qn(path: Path, name: str) -> str:
    return f"{path.as_posix()}::{name}"


def _references(store: GraphStore) -> set[tuple[str, str]]:
    rows = store._conn.execute(
        "SELECT source_qualified, target_qualified FROM edges WHERE kind = 'REFERENCES'"
    ).fetchall()
    return {(row[0], row[1]) for row in rows}


def _dead_names(store: GraphStore) -> set[str]:
    return {item["name"] for item in find_dead_code(store)}


def _parsed_references(path: Path) -> set[tuple[str, str]]:
    _, edges = CodeParser().parse_file(path)
    return {(e.source, e.target) for e in edges if e.kind == "REFERENCES"}


def test_imported_handler_resolves_to_the_file_that_defines_it(tmp_path):
    handlers = _write(
        tmp_path / "src" / "handlers.ts",
        "export function handleSave(): void {}\n"
        "export function neverUsed(): void {}\n",
    )
    app = _write(
        tmp_path / "src" / "App.tsx",
        "import { handleSave } from './handlers'\n"
        "export function App() {\n"
        "  return <button onClick={handleSave}>save</button>\n"
        "}\n",
    )
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        assert (_qn(app, "App"), _qn(handlers, "handleSave")) in _references(store)
        dead = _dead_names(store)
    assert "handleSave" not in dead
    assert "neverUsed" in dead


@pytest.mark.parametrize("suffix", [".jsx", ".js"])
def test_plain_javascript_files_get_the_edge(tmp_path, suffix):
    source = _write(
        tmp_path / f"Legacy{suffix}",
        "function onPress() {}\n"
        "export function Legacy() {\n"
        "  return <a onClick={onPress}>go</a>\n"
        "}\n",
    )
    assert (_qn(source, "Legacy"), _qn(source, "onPress")) in _parsed_references(source)


def test_class_component_render_is_the_source(tmp_path):
    source = _write(
        tmp_path / "Panel.tsx",
        "function handleClose() {}\n"
        "export class Panel {\n"
        "  render() {\n"
        "    return <button onClick={handleClose} />\n"
        "  }\n"
        "}\n",
    )
    assert (_qn(source, "Panel.render"), _qn(source, "handleClose")) in _parsed_references(
        source
    )


def test_prop_inside_jsx_that_is_itself_a_prop_value(tmp_path):
    source = _write(
        tmp_path / "Page.tsx",
        "function handleCancel() {}\n"
        "function HomePage() { return <div /> }\n"
        "export function Page() {\n"
        "  return <Dialog body={HomePage} footer={<b onClick={handleCancel} />} />\n"
        "}\n",
    )
    refs = _parsed_references(source)
    assert (_qn(source, "Page"), _qn(source, "handleCancel")) in refs
    assert (_qn(source, "Page"), _qn(source, "HomePage")) in refs


def test_top_level_arrow_handler_that_is_not_exported(tmp_path):
    """File-scope names leave out a ``const`` that is not exported (#1235)."""
    source = _write(
        tmp_path / "Save.tsx",
        "const handleSave = () => {}\n"
        "export function Save() {\n"
        "  return <button onClick={handleSave}>save</button>\n"
        "}\n",
    )
    assert (_qn(source, "Save"), _qn(source, "handleSave")) in _parsed_references(source)


def test_class_component_reaches_a_top_level_arrow_handler(tmp_path):
    source = _write(
        tmp_path / "Close.tsx",
        "const handleClose = () => {}\n"
        "export class Close {\n"
        "  render() {\n"
        "    return <button onClick={handleClose} />\n"
        "  }\n"
        "}\n",
    )
    assert (_qn(source, "Close.render"), _qn(source, "handleClose")) in _parsed_references(
        source
    )


def test_module_scope_jsx_is_credited_to_the_file(tmp_path):
    source = _write(
        tmp_path / "element.tsx",
        "function handleSave() {}\n"
        "export const element = <button onClick={handleSave} />\n",
    )
    assert (source.as_posix(), _qn(source, "handleSave")) in _parsed_references(source)


def test_member_expression_props_emit_nothing(tmp_path):
    """``{this.save}`` and ``{props.onSave}`` are not bare names, so no edge."""
    source = _write(
        tmp_path / "Member.tsx",
        "function save() {}\n"
        "export function Member(props) {\n"
        "  return <a onClick={this.save} onBlur={props.save} />\n"
        "}\n",
    )
    assert _parsed_references(source) == set()


def test_update_drops_the_edge_with_the_prop_and_restores_it(tmp_path):
    with_prop = (
        "function handleSave() {}\n"
        "export function App() {\n"
        "  return <button onClick={handleSave}>save</button>\n"
        "}\n"
    )
    without_prop = with_prop.replace(" onClick={handleSave}", "")
    app = _write(tmp_path / "App.tsx", with_prop)
    edge = (_qn(app, "App"), _qn(app, "handleSave"))
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()

    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        assert edge in _references(store)
        assert "handleSave" not in _dead_names(store)

    app.write_text(without_prop, encoding="utf-8")
    with GraphStore(graph_dir / "graph.db") as store:
        assert incremental_update(tmp_path, store, changed_files=["App.tsx"])["errors"] == []
        assert edge not in _references(store)
        assert "handleSave" in _dead_names(store)

    app.write_text(with_prop, encoding="utf-8")
    with GraphStore(graph_dir / "graph.db") as store:
        assert incremental_update(tmp_path, store, changed_files=["App.tsx"])["errors"] == []
        assert edge in _references(store)
        assert "handleSave" not in _dead_names(store)
