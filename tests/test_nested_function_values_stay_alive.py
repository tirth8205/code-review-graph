"""A function defined inside another function and passed as a value stays alive.

Issue #1235: ``retry(_post_batch)`` and ``<List onSelect={onSelectOwner} />``
gave no edge when the function they pass is defined inside the enclosing
function, so ``dead-code`` reported it. PR #1237 covered file-scope functions
and left nested ones for later. Only a definition the reference can see counts:
one in an enclosing body, not one in an unrelated function, not a method by its
bare name, and not one hidden by a parameter of the same name. The edge goes to
that definition even when a method elsewhere in the file shares its name.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.refactor import find_dead_code


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _qn(path: Path, name: str) -> str:
    return f"{path.as_posix()}::{name}"


def _references(path: Path) -> set[tuple[str, str]]:
    _, edges = CodeParser().parse_file(path)
    return {(e.source, e.target) for e in edges if e.kind == "REFERENCES"}


def _dead_names(root: Path) -> set[str]:
    graph_dir = root / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(root, store)["errors"] == []
        return {item["name"] for item in find_dead_code(store)}


_WORKER = (
    "def retry(fn):\n"
    "    return fn()\n"
    "\n"
    "\n"
    "def send():\n"
    "    def _post_batch():\n"
    "        return 1\n"
    "\n"
    "    def _never_passed():\n"
    "        return 2\n"
    "\n"
    "    return retry(_post_batch)\n"
)


def test_python_nested_function_passed_as_an_argument(tmp_path):
    worker = _write(tmp_path / "worker.py", _WORKER)
    assert (_qn(worker, "send"), _qn(worker, "_post_batch")) in _references(worker)
    dead = _dead_names(tmp_path)
    assert "_post_batch" not in dead
    assert "_never_passed" in dead


def test_python_nested_function_passed_by_keyword_in_a_method(tmp_path):
    source = _write(
        tmp_path / "pool.py",
        "class Pool:\n"
        "    def start(self):\n"
        "        @trace\n"
        "        def _worker():\n"
        "            pass\n"
        "        spawn(target=_worker)\n",
    )
    assert (_qn(source, "Pool.start"), _qn(source, "Pool._worker")) in _references(source)


def test_the_nested_function_wins_over_a_method_of_the_same_name(tmp_path):
    source = _write(
        tmp_path / "jobs.py",
        "class Job:\n"
        "    def _worker(self):\n"
        "        pass\n"
        "\n"
        "\n"
        "def start():\n"
        "    def _worker():\n"
        "        pass\n"
        "    spawn(target=_worker)\n",
    )
    refs = _references(source)
    assert (_qn(source, "start"), _qn(source, "_worker")) in refs
    assert (_qn(source, "start"), _qn(source, "Job._worker")) not in refs


def test_a_method_of_a_local_class_reaches_the_enclosing_function(tmp_path):
    source = _write(
        tmp_path / "factory.py",
        "def build():\n"
        "    def make():\n"
        "        pass\n"
        "\n"
        "    class Local:\n"
        "        def go(self):\n"
        "            run(make)\n"
        "\n"
        "    return Local\n",
    )
    assert (_qn(source, "Local.go"), _qn(source, "make")) in _references(source)


def test_tsx_nested_function_passed_as_a_jsx_prop(tmp_path):
    keys = _write(
        tmp_path / "src" / "Keys.tsx",
        "export function Panel() {\n"
        "  function onSelectOwner(id: string) {\n"
        "    console.log(id)\n"
        "  }\n"
        "  return <List onSelect={onSelectOwner} />\n"
        "}\n",
    )
    assert (_qn(keys, "Panel"), _qn(keys, "onSelectOwner")) in _references(keys)
    assert "onSelectOwner" not in _dead_names(tmp_path)


def test_tsx_nested_arrow_handler_passed_as_a_jsx_prop(tmp_path):
    app = _write(
        tmp_path / "App.tsx",
        "export function App() {\n"
        "  const handleSave = () => {}\n"
        "  return <button onClick={handleSave}>save</button>\n"
        "}\n",
    )
    assert (_qn(app, "App"), _qn(app, "handleSave")) in _references(app)


def test_javascript_nested_listener_passed_to_add_event_listener(tmp_path):
    source = _write(
        tmp_path / "keys.js",
        "export function useKeys() {\n"
        "  function handleKeyDown(e) {}\n"
        "  window.addEventListener('keydown', handleKeyDown)\n"
        "}\n",
    )
    assert (_qn(source, "useKeys"), _qn(source, "handleKeyDown")) in _references(source)


def test_javascript_nested_function_in_object_and_array_values(tmp_path):
    source = _write(
        tmp_path / "routes.js",
        "export function routes() {\n"
        "  function home() {}\n"
        "  function about() {}\n"
        "  function help() {}\n"
        "  return { home, page: about, list: [help] }\n"
        "}\n",
    )
    refs = _references(source)
    for name in ("home", "about", "help"):
        assert (_qn(source, "routes"), _qn(source, name)) in refs


def test_a_nested_function_in_another_function_is_not_visible(tmp_path):
    source = _write(
        tmp_path / "scope.js",
        "function first() { function renderRow() {} }\n"
        "function second() { run(renderRow) }\n",
    )
    assert not any(target.endswith("renderRow") for _, target in _references(source))
    assert "renderRow" in _dead_names(tmp_path)


def test_a_parameter_hides_the_nested_function_it_shares_a_name_with(tmp_path):
    source = _write(
        tmp_path / "shadow.py",
        "def outer():\n"
        "    def format_row():\n"
        "        pass\n"
        "\n"
        "    def inner(format_row):\n"
        "        run(format_row)\n"
        "\n"
        "    return inner\n",
    )
    assert not any(target.endswith("format_row") for _, target in _references(source))


def test_a_method_is_not_visible_by_bare_name_inside_another_method(tmp_path):
    source = _write(
        tmp_path / "methods.py",
        "class Box:\n"
        "    def format_row(self):\n"
        "        pass\n"
        "\n"
        "    def m(self):\n"
        "        run(format_row)\n",
    )
    assert not any(target.endswith("format_row") for _, target in _references(source))
