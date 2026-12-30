"""A plain Python call inside a function never means a method of the class.

Issue #1333, PR #1335: ``ip_address(self.host)`` inside ``Peer.ip_address``
and ``sorted(xs)`` inside ``Report.sorted`` were linked to the method they sit
in, as if it called itself. Python looks a bare name up in the function, the
functions around it, the module and the builtins, never in a class body. The
parser now leaves such a call bare, and the post-build resolver and the
``callers_of`` fallback keep it away from methods too. A function nested in a
method, and a call written in the class body itself, still find their match.
"""

from __future__ import annotations

from pathlib import Path

from code_review_graph.constants import SKIPS_CLASS_SCOPE_KEY
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools import query_graph

_PEER = (
    "from ipaddress import ip_address\n"
    "\n"
    "\n"
    "class Peer:\n"
    "    host = '10.0.0.1'\n"
    "\n"
    "    def ip_address(self):\n"
    "        return ip_address(self.host)\n"
    "\n"
    "\n"
    "class Report:\n"
    "    def sorted(self):\n"
    "        return sorted([3, 1])\n"
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _qn(path: Path, name: str) -> str:
    return f"{path.as_posix()}::{name}"


def _build(root: Path) -> GraphStore:
    graph_dir = root / ".code-review-graph"
    graph_dir.mkdir()
    store = GraphStore(graph_dir / "graph.db")
    assert full_build(root, store)["errors"] == []
    # The bare-call resolver runs here, as after ``code-review-graph build``.
    run_post_processing(store)
    return store


def _calls_from(store: GraphStore, source: str) -> dict[int, tuple[str, dict]]:
    return {
        edge.line: (edge.target_qualified, edge.extra)
        for edge in store.get_edges_by_source(source)
        if edge.kind == "CALLS"
    }


def _caller_names(root: Path, qualified_name: str) -> set[str]:
    result = query_graph(
        pattern="callers_of",
        target=qualified_name,
        repo_root=str(root),
        detail_level="standard",
        max_results=500,
    )
    assert result["status"] == "ok", result
    return {r["name"] for r in result["results"]}


def test_builtin_and_import_calls_stay_off_the_method(tmp_path):
    peer = _write(tmp_path / "peer.py", _PEER)
    with _build(tmp_path) as store:
        ip_calls = _calls_from(store, _qn(peer, "Peer.ip_address"))
        sorted_calls = _calls_from(store, _qn(peer, "Report.sorted"))
    assert ip_calls[8] == ("ip_address", {SKIPS_CLASS_SCOPE_KEY: True})
    assert sorted_calls[13] == ("sorted", {SKIPS_CLASS_SCOPE_KEY: True})
    assert "ip_address" not in _caller_names(tmp_path, _qn(peer, "Peer.ip_address"))
    assert "sorted" not in _caller_names(tmp_path, _qn(peer, "Report.sorted"))


def test_post_build_resolver_skips_methods_in_imported_files(tmp_path):
    _write(
        tmp_path / "helpers.py",
        "def ip_address(value):\n"
        "    return value\n"
        "\n"
        "\n"
        "class Sorter:\n"
        "    def sorted(self):\n"
        "        return []\n",
    )
    peer = _write(
        tmp_path / "peer.py",
        "from helpers import Sorter, ip_address\n" + _PEER.split("\n", 1)[1],
    )
    with _build(tmp_path) as store:
        ip_calls = _calls_from(store, _qn(peer, "Peer.ip_address"))
        sorted_calls = _calls_from(store, _qn(peer, "Report.sorted"))
    # The module-level function the file imports is still the answer.
    assert ip_calls[8][0] == _qn(tmp_path / "helpers.py", "ip_address")
    # A method of an imported class is no answer for a plain name.
    assert sorted_calls[13][0] == "sorted"


def test_nested_function_and_class_body_calls_keep_their_match(tmp_path):
    source = _write(
        tmp_path / "shapes.py",
        "class Shape:\n"
        "    def scale(x):\n"
        "        return x\n"
        "\n"
        "    unit = scale(1)\n"
        "\n"
        "    def area(self):\n"
        "        def inner():\n"
        "            return 1\n"
        "        return inner()\n"
        "\n"
        "    def grow(self):\n"
        "        return self.area()\n",
    )
    with _build(tmp_path) as store:
        body_calls = _calls_from(store, source.as_posix())
        area_calls = _calls_from(store, _qn(source, "Shape.area"))
        grow_calls = _calls_from(store, _qn(source, "Shape.grow"))
    assert body_calls[5] == (_qn(source, "Shape.scale"), {})
    assert area_calls[10] == (_qn(source, "Shape.inner"), {})
    assert grow_calls[13][0] == _qn(source, "Shape.area")


def test_nested_class_is_not_a_bare_name_in_a_method(tmp_path):
    source = _write(
        tmp_path / "outer.py",
        "class Outer:\n"
        "    class Inner:\n"
        "        def helper(self):\n"
        "            return 1\n"
        "\n"
        "        def run(self):\n"
        "            return helper()\n"
        "\n"
        "    def make(self):\n"
        "        return Inner()\n",
    )
    with _build(tmp_path) as store:
        run_calls = _calls_from(store, _qn(source, "Inner.run"))
        make_calls = _calls_from(store, _qn(source, "Outer.make"))
    assert run_calls[7] == ("helper", {SKIPS_CLASS_SCOPE_KEY: True})
    assert make_calls[10] == ("Inner", {SKIPS_CLASS_SCOPE_KEY: True})
