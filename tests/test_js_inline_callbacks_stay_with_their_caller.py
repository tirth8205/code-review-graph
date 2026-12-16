"""Calls in inline JS and TS callbacks stay with their caller (PR #1238, issue #1236).

A callback with one bare parameter, such as ``it("adds", done => ...)`` or
``items.map(s => shout(s))``, used to become a ``Function`` node named after
that parameter. The calls inside it then belonged to that made-up node, so:

* the code a test calls through such a callback had no ``TESTED_BY`` edge and
  showed up as untested;
* ``callers_of`` named the parameter (``s``, ``m``) instead of the real caller,
  in a Vue ``<script>`` block as much as in a plain file;
* an ``update`` after an edit brought the made-up nodes back.

These tests pin the full build and the incremental update, not just the parser.
"""

import subprocess
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update

_MATH = """\
export function add(a, b) { return a + b; }
export function double(n) { return add(n, n); }
"""

_MATH_TEST = """\
import { add, double } from "./math";
describe("math", () => {
  it("adds", done => {
    expect(add(1, 2)).toBe(3);
    done();
  });
  it("doubles", () => {
    [1, 2].forEach(n => expect(double(n)).toBe(n * 2));
  });
});
"""

_VUE = """\
<template><ul><li v-for="i in items">{{ i }}</li></ul></template>
<script>
function shout(s) { return s.toUpperCase(); }
export default {
  methods: {
    loud(items) { return items.map(s => shout(s)); }
  }
};
</script>
"""

_APP_BEFORE = """\
function logIt(m: string) { return m; }
export function App(items: string[]) {
  return items.length;
}
"""

_APP_AFTER = """\
function logIt(m: string) { return m; }
export function App(items: string[]) {
  items.forEach(m => logIt(m));
  return items.length;
}
"""


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=root, check=True, capture_output=True,
    )


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path.resolve()
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def _function_names(store: GraphStore, path: Path) -> set[str]:
    return {
        node.name for node in store.get_nodes_by_file(str(path))
        if node.kind in ("Function", "Test")
    }


def _callers(store: GraphStore, qualified: str) -> set[str]:
    return {
        edge.source_qualified.rsplit("::", 1)[-1]
        for edge in store.get_edges_by_target(qualified)
        if edge.kind == "CALLS"
    }


@pytest.mark.parametrize("ext", ["js", "ts"])
def test_code_called_from_a_bare_parameter_test_callback_is_covered(tmp_path, ext):
    root = _repo(tmp_path, {
        f"src/math.{ext}": _MATH,
        f"src/math.test.{ext}": _MATH_TEST,
    })
    src = root / "src"

    with GraphStore(root / "graph.db") as store:
        assert full_build(root, store)["errors"] == []

        test_names = _function_names(store, src / f"math.test.{ext}")
        assert "done" not in test_names
        assert "n" not in test_names

        math = (src / f"math.{ext}").as_posix()
        add_tests = {t["name"] for t in store.get_transitive_tests(f"{math}::add")}
        double_tests = {t["name"] for t in store.get_transitive_tests(f"{math}::double")}

    assert "it:adds@L3" in add_tests
    assert "it:doubles@L7" in double_tests


def test_callback_in_a_vue_script_block_leaves_the_call_with_its_method(tmp_path):
    root = _repo(tmp_path, {"src/Widget.vue": _VUE})
    vue = root / "src" / "Widget.vue"

    with GraphStore(root / "graph.db") as store:
        assert full_build(root, store)["errors"] == []

        assert _function_names(store, vue) == {"shout", "loud"}
        assert _callers(store, f"{vue.as_posix()}::shout") == {"loud"}


def test_update_after_an_edit_keeps_the_callback_call_with_its_function(tmp_path):
    root = _repo(tmp_path, {"src/App.tsx": _APP_BEFORE})
    app = root / "src" / "App.tsx"

    with GraphStore(root / "graph.db") as store:
        assert full_build(root, store)["errors"] == []

        app.write_text(_APP_AFTER, encoding="utf-8")
        result = incremental_update(root, store, changed_files=["src/App.tsx"])
        assert result["errors"] == []

        assert _function_names(store, app) == {"logIt", "App"}
        assert _callers(store, f"{app.as_posix()}::logIt") == {"App"}
