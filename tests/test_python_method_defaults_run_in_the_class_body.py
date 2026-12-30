"""A call in a method's default value can mean a member of the class body.

``def m(self, value=scale(3))`` runs ``scale(3)`` while the class body runs,
before ``m`` exists, so a plain name there finds a method or nested class
defined above it. The same goes for a method's decorators and annotations and
for a nested class's bases. The rule that a plain call in a function never
means a class member (#1333) took these calls for part of the method, and the
link to ``C.scale`` was lost. The bodies of functions, lambdas and
comprehensions still cannot see the class body.

From the second review of promotion PR #1403.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.constants import SKIPS_CLASS_SCOPE_KEY
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools import query_graph

_LIB = "def scale(n):\n    return n\n"
_SCALE = "class C:\n    def scale(n):\n        return n\n"


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _targets(path: Path, name: str, kind: str = "CALLS") -> list[str]:
    """Targets of the *kind* edges to *name*, without this file's own path."""
    _, edges = CodeParser().parse_file(path)
    return [
        edge.target.removeprefix(f"{path.as_posix()}::")
        for edge in edges
        if edge.kind == kind and edge.target.rsplit("::", 1)[-1].rsplit(".", 1)[-1] == name
    ]


@pytest.mark.parametrize(
    "method",
    [
        pytest.param("def m(self, value=scale(3)): return value", id="default"),
        pytest.param("def m(self, *, value: int = scale(3)): return value", id="typed default"),
        pytest.param("async def m(self, value=scale(3)): return value", id="async"),
        pytest.param("def m(self, value=[1, (scale(3),)]): return value", id="inside a value"),
        pytest.param("def m(self, value: scale(3)): return value", id="parameter annotation"),
        pytest.param("def m(self) -> scale(3): return 1", id="return annotation"),
        pytest.param("@scale(3)\n    def m(self): return 1", id="decorator"),
        pytest.param("def m(self, f=lambda n=scale(3): n): return f", id="lambda default"),
        pytest.param("def m(self, v=[n for n in scale(3)]): return v", id="first iterable"),
        pytest.param("class N(scale(3)): pass", id="nested class base"),
        pytest.param("unit = scale(3)", id="class body"),
    ],
)
@pytest.mark.parametrize(
    "outside",
    [
        pytest.param("", id="only in the class"),
        pytest.param("from lib import scale\n", id="also imported"),
        pytest.param("def scale(n): return -n\n", id="also in the module"),
    ],
)
def test_a_call_that_runs_in_the_class_body_reaches_its_member(tmp_path, outside, method):
    _write(tmp_path / "lib.py", _LIB)
    app = _write(tmp_path / "app.py", f"{outside}{_SCALE}    {method}\n")

    assert _targets(app, "scale") == ["C.scale"]


@pytest.mark.parametrize(
    "method",
    [
        pytest.param("def m(self): return scale(3)", id="method body"),
        pytest.param("def m(self, f=lambda: scale(3)): return f", id="lambda body"),
        pytest.param("def m(self, v=[scale(n) for n in (1, 2)]): return v", id="comprehension"),
        pytest.param(
            "def m(self, v=[k for n in (1, 2) for k in scale(n)]): return v",
            id="second iterable",
        ),
        pytest.param(
            "def m(self):\n        def inner(v=scale(3)): return v\n        return inner",
            id="default of a function in the method",
        ),
        pytest.param(
            "class N:\n        def m(self, v=scale(3)): return v",
            id="default in a nested class",
        ),
    ],
)
def test_a_call_that_does_not_run_in_the_class_body_stays_off_its_member(tmp_path, method):
    lib = _write(tmp_path / "lib.py", _LIB)
    alone = _write(tmp_path / "alone.py", f"{_SCALE}    {method}\n")
    imported = _write(
        tmp_path / "imported.py", f"from lib import scale\n{_SCALE}    {method}\n",
    )

    assert _targets(alone, "scale") == ["scale"]
    assert _targets(imported, "scale") == [f"{lib.as_posix()}::scale"]


def test_only_a_member_defined_above_the_call_counts(tmp_path):
    lib = _write(tmp_path / "lib.py", _LIB)
    app = _write(
        tmp_path / "app.py",
        "from lib import scale\n"
        "class C:\n"
        "    def early(self, value=scale(1)): return value\n"
        "    def scale(self, value=scale(2)): return value\n"
        "    def late(self, value=scale(3)): return value\n",
    )

    assert _targets(app, "scale") == [f"{lib.as_posix()}::scale"] * 2 + ["C.scale"]


def test_an_import_in_the_class_body_replaces_the_member_above_it(tmp_path):
    lib = _write(tmp_path / "lib.py", _LIB).as_posix()
    app = _write(
        tmp_path / "app.py",
        f"{_SCALE}"
        "    def before(self, value=scale(1)): return value\n"
        "    from lib import scale\n"
        "    def after(self, value=scale(2)): return value\n",
    ).as_posix()
    with GraphStore(tmp_path / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        run_post_processing(store)
        targets = {
            method: [
                edge.target_qualified
                for edge in store.get_edges_by_source(f"{app}::C.{method}")
                if edge.kind == "CALLS"
            ]
            for method in ("before", "after")
        }

    assert targets == {"before": [f"{app}::C.scale"], "after": [f"{lib}::scale"]}


def test_a_member_below_an_import_in_the_class_body_replaces_it(tmp_path):
    _write(tmp_path / "lib.py", _LIB)
    app = _write(
        tmp_path / "app.py",
        "class C:\n"
        "    from lib import scale\n"
        "    def scale(n): return n\n"
        "    def m(self, value=scale(3)): return value\n",
    )

    assert _targets(app, "scale") == ["C.scale"]


def test_a_base_class_member_is_not_in_the_class_body(tmp_path):
    app = _write(
        tmp_path / "app.py",
        f"{_SCALE}class D(C):\n    def m(self, value=scale(3)): return value\n",
    )

    assert _targets(app, "scale") == ["scale"]


def test_the_member_of_the_right_class_is_named(tmp_path):
    # ``Same`` exists twice, so its methods carry their full scope.
    app = _write(
        tmp_path / "app.py",
        "class A:\n"
        "    class Same:\n"
        "        def scale(n): return n\n"
        "        def m(self, value=scale(1)): return value\n"
        "class B:\n"
        "    class Same:\n"
        "        if True:\n"
        "            @staticmethod\n"
        "            def scale(n): return n\n"
        "        def m(self, value=scale(2)): return value\n"
        "def make():\n"
        "    class Local:\n"
        "        class Unit: pass\n"
        "        def scale(n): return n\n"
        "        def m(self, value=scale(3), unit=Unit()): return value\n"
        "    return Local\n",
    )

    nodes, _ = CodeParser().parse_file(app)
    known = {f"{node.parent_name}.{node.name}" for node in nodes}
    assert _targets(app, "scale") == ["A.Same.scale", "B.Same.scale", "Local.scale"]
    assert _targets(app, "Unit") == ["Local.Unit"]
    assert known >= {"A.Same.scale", "B.Same.scale", "Local.scale", "Local.Unit"}


def test_a_method_passed_on_in_a_default_value_is_a_reference(tmp_path):
    app = _write(
        tmp_path / "app.py",
        "def wrap(f): return f\n"
        f"{_SCALE}"
        "    def m(self, f=wrap(scale), g={'a': scale}, h=[scale]): return f\n"
        "    def body(self): return wrap(scale)\n",
    )

    assert _targets(app, "scale", "REFERENCES") == ["C.scale"] * 3


def test_built_graph_links_the_default_value_to_the_member(tmp_path):
    app = _write(
        tmp_path / "app.py",
        f"{_SCALE}"
        "    def m(self, value=scale(3)): return value\n"
        "    def body(self): return scale(4)\n",
    )
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        run_post_processing(store)
        body = [
            (edge.target_qualified, edge.extra)
            for edge in store.get_edges_by_source(f"{app.as_posix()}::C.body")
            if edge.kind == "CALLS"
        ]
    callers = query_graph("callers_of", f"{app.as_posix()}::C.scale", repo_root=str(tmp_path))

    assert body == [("scale", {SKIPS_CLASS_SCOPE_KEY: True})]
    assert callers["status"] == "ok"
    assert [row["name"] for row in callers["results"]] == ["m"]
