"""An update keeps a file's rows when a grammar its parse needed did not load.

Some parsers still return a File node, and whatever their own fallbacks find,
when a grammar does not load: SQL keeps its regex passes, and Vue, Svelte and
notebooks hand their script blocks and cells to another grammar. The update
must not store that part result over the rows a full parse stored. A dbt model
needs no grammar, and an emptied file has nothing a grammar could find, so
both are still stored.

From review of promotion PR #1403.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from code_review_graph import incremental
from code_review_graph import parser as parser_module
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update


@pytest.fixture(autouse=True)
def _clear_probe_cache(monkeypatch):
    # A thread pool shares the probe results this test sets.
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
    parser_module._clear_parser_probe_cache()
    yield
    parser_module._clear_parser_probe_cache()


def _notebook(name: str) -> str:
    return json.dumps({
        "metadata": {"kernelspec": {"language": "python"}},
        "cells": [{"cell_type": "code", "source": [f"def {name}():\n", "    pass\n"]}],
    })


def _vue(name: str) -> str:
    return (
        "<template><div/></template>\n<script lang=\"ts\">\n"
        f"export function {name}(): number {{ return 1 }}\n</script>\n"
    )


def _svelte(name: str) -> str:
    return (
        "<script lang=\"ts\">\n"
        f"export function {name}(): number {{ return 1 }}\n</script>\n<div/>\n"
    )


# (suffix, grammar that fails, source naming a declaration)
CASES = [
    pytest.param(".sql", "sql", lambda name: f"CREATE TABLE {name} (id INT);\n", id="sql"),
    pytest.param(".vue", "typescript", _vue, id="vue-script"),
    pytest.param(".ipynb", "python", _notebook, id="notebook-cells"),
]


def _names(store: GraphStore, root: Path, files: list[str]) -> set[str]:
    return {node.name for f in files for node in store.get_nodes_by_file(str(root / f))}


@pytest.mark.parametrize("file_count", [1, 9], ids=["serial", "parallel"])
@pytest.mark.parametrize(("suffix", "grammar", "source"), CASES)
def test_update_keeps_rows_when_a_needed_grammar_did_not_load(
    tmp_path, monkeypatch, file_count, suffix, grammar, source,
):
    files = [f"part_{i}{suffix}" for i in range(file_count)]
    for name in files:
        (tmp_path / name).write_text(source("before"), encoding="utf-8")

    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        assert "before" in _names(store, tmp_path, files)
        for name in files:
            (tmp_path / name).write_text(source("after"), encoding="utf-8")

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, grammar, False)
        failed = incremental_update(tmp_path, store, changed_files=files)
        kept = _names(store, tmp_path, files)

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, grammar, True)
        incremental_update(tmp_path, store, changed_files=files)
        updated = _names(store, tmp_path, files)

    assert sorted(error["file"] for error in failed["errors"]) == files
    assert {error["error"] for error in failed["errors"]} == {
        incremental._GRAMMAR_NOT_LOADED
    }
    assert "before" in kept and "after" not in kept
    assert "after" in updated and "before" not in updated


def test_worker_reports_a_part_parse_and_still_returns_it(tmp_path, monkeypatch):
    """A full build stores what the worker found; an update keeps the old rows."""
    source = _vue("before").encode()
    (tmp_path / "Comp.vue").write_bytes(source)
    monkeypatch.setattr(incremental, "_PARSE_WORKER_STATE", incremental.threading.local())
    monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "typescript", False)

    rel_path, nodes, _edges, error, fhash = incremental._parse_single_file(
        ("Comp.vue", str(tmp_path)),
    )

    assert rel_path == "Comp.vue"
    assert [node.kind for node in nodes] == ["File"]
    assert error == incremental._GRAMMAR_NOT_LOADED
    assert fhash == hashlib.sha256(source).hexdigest()


def test_build_still_stores_what_a_part_parse_found(tmp_path, monkeypatch):
    """There are no old rows to keep, so the File node is better than nothing."""
    (tmp_path / "schema.sql").write_text("CREATE TABLE users (id INT);\n", encoding="utf-8")
    monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "sql", False)

    with GraphStore(tmp_path / "graph.db") as store:
        result = full_build(tmp_path, store)
        kinds = [node.kind for node in store.get_nodes_by_file(str(tmp_path / "schema.sql"))]

    assert result["errors"] == []
    assert kinds == ["File"]


def test_update_stores_a_dbt_model_without_the_sql_grammar(tmp_path, monkeypatch):
    """A dbt model is read without the grammar, so its parse is whole."""
    model = tmp_path / "orders.sql"
    model.write_text("select * from {{ ref('customers') }}\n", encoding="utf-8")
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        model.write_text("select * from {{ ref('users') }}\n", encoding="utf-8")

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "sql", False)
        result = incremental_update(tmp_path, store, changed_files=["orders.sql"])
        stored = store.get_nodes_by_file(str(model))

    assert result["errors"] == []
    assert {node.name for node in stored} >= {"orders"}
    assert {node.file_hash for node in stored} == {
        hashlib.sha256(model.read_bytes()).hexdigest()
    }


def test_update_clears_an_emptied_file_without_its_grammar(tmp_path, monkeypatch):
    """An empty file has nothing a grammar could find, so its rows go."""
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE users (id INT);\n", encoding="utf-8")
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        schema.write_text("\n", encoding="utf-8")

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "sql", False)
        result = incremental_update(tmp_path, store, changed_files=["schema.sql"])
        names = {node.name for node in store.get_nodes_by_file(str(schema))}

    assert result["errors"] == []
    assert "users" not in names


def test_update_clears_an_emptied_file_whose_grammar_loads(tmp_path):
    schema = tmp_path / "schema.sql"
    schema.write_text("CREATE TABLE users (id INT);\n", encoding="utf-8")
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        schema.write_text("", encoding="utf-8")

        result = incremental_update(tmp_path, store, changed_files=["schema.sql"])
        names = {node.name for node in store.get_nodes_by_file(str(schema))}

    assert result["errors"] == []
    assert "users" not in names


def test_update_stores_svelte_parsed_with_the_vue_fallback(tmp_path, monkeypatch):
    """Without the Svelte grammar the Vue one reads the file, so the parse is whole."""
    component = tmp_path / "Comp.svelte"
    component.write_text(_svelte("before"), encoding="utf-8")
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        component.write_text(_svelte("after"), encoding="utf-8")

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "svelte", False)
        result = incremental_update(tmp_path, store, changed_files=["Comp.svelte"])
        names = {node.name for node in store.get_nodes_by_file(str(component))}

    assert result["errors"] == []
    assert "after" in names and "before" not in names


def test_update_stores_a_file_when_only_an_imported_file_lacks_its_grammar(
    tmp_path, monkeypatch,
):
    """Reading another file's exports is not reading this file.

    The TypeScript file is whole without the JavaScript grammar: only the link
    to its import is lost, as a full build would lose it.
    """
    (tmp_path / "handler.js").write_text(
        "export function run() { return 0 }\nexport default () => 1\n", encoding="utf-8",
    )
    app = tmp_path / "app.ts"
    app.write_text(
        "import run from './handler'\nexport function before() { return run() }\n",
        encoding="utf-8",
    )
    asked: set[tuple[str, str]] = set()
    helpers = ("_resolve_exported_symbol", "_js_default_export_names")
    for helper in helpers:
        original = getattr(parser_module.CodeParser, helper)

        def spy(self, module_file, *args, _helper=helper, _original=original, **kwargs):
            asked.add((_helper, Path(module_file).name))
            return _original(self, module_file, *args, **kwargs)

        monkeypatch.setattr(parser_module.CodeParser, helper, spy)
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        app.write_text(app.read_text(encoding="utf-8").replace("before", "after"))
        asked.clear()

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "javascript", False)
        result = incremental_update(tmp_path, store, changed_files=["app.ts"])
        names = {node.name for node in store.get_nodes_by_file(str(app))}

    # Both readers of another file's exports were asked about handler.js.
    assert {(helper, "handler.js") for helper in helpers} <= asked
    assert result["errors"] == []
    assert "after" in names and "before" not in names
