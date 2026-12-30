"""A function's own import hides a same-named binding of an enclosing function.

From review of promotion PR #1403. When ``outer(helper)`` holds an inner
function that runs ``from util import helper`` and then calls ``helper()``,
the call reaches the imported function, not the outer parameter. The import
binds the name in the inner scope, so the outward search for a shadowing
binding stops there, and the call resolves through that import.

The file's own import or function of that name is hidden too, so when the inner
import names something else the call must not reach it (PR #1406).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph

_MAIN = (
    "from util import helper\n"
    "from util import helper as run\n"
    "\n"
    "\n"
    "def outer(helper):\n"
    "    def inner():\n"
    "        from util import helper\n"
    "        return helper()\n"
    "    return inner, helper()\n"
    "\n"
    "\n"
    "def aliased(run):\n"
    "    def inner_alias():\n"
    "        from util import helper as run\n"
    "        return run()\n"
    "    return inner_alias\n"
    "\n"
    "\n"
    "def by_local(fn):\n"
    "    helper = fn\n"
    "\n"
    "    def inner_local():\n"
    "        import util\n"
    "        from util import helper\n"
    "        return helper()\n"
    "    return inner_local\n"
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _calls(path: Path) -> dict[str, list[tuple[str, dict]]]:
    _, edges = CodeParser().parse_file(path)
    out: dict[str, list[tuple[str, dict]]] = {}
    for edge in edges:
        if edge.kind == "CALLS":
            src = edge.source.rsplit("::", 1)[-1]
            out.setdefault(src, []).append((edge.target, edge.extra))
    return out


def test_inner_import_beats_outer_parameter(tmp_path):
    util = _write(tmp_path / "util.py", "def helper():\n    return 1\n")
    main = _write(tmp_path / "main.py", _MAIN)
    imported = f"{util.as_posix()}::helper"
    calls = _calls(main)

    [(target, extra)] = calls["inner"]
    assert target == imported
    assert "shadowed_bare_call" not in extra

    [(target, extra)] = calls["inner_alias"]
    assert target == imported
    assert "shadowed_bare_call" not in extra

    [(target, extra)] = calls["inner_local"]
    assert target == imported
    assert "shadowed_bare_call" not in extra

    # The import binds the name only inside ``inner``: ``outer``'s own call
    # still reaches its parameter.
    [(target, extra)] = calls["outer"]
    assert target == "helper"
    assert extra["shadowed_bare_call"] == "value"


def test_built_graph_links_the_inner_call_to_the_import(tmp_path):
    util = _write(tmp_path / "util.py", "def helper():\n    return 1\n")
    _write(tmp_path / "main.py", _MAIN)
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        run_post_processing(store)
        rows = store._conn.execute(
            "SELECT source_qualified, target_qualified, confidence_tier "
            "FROM edges WHERE kind = 'CALLS'"
        ).fetchall()
    edges = {
        (row[0].rsplit("::", 1)[-1], row[1]): row[2] for row in rows
    }
    imported = f"{util.as_posix()}::helper"
    assert edges[("inner", imported)] == "EXTRACTED"
    assert edges[("inner_alias", imported)] == "EXTRACTED"
    assert edges[("inner_local", imported)] == "EXTRACTED"
    assert ("outer", imported) not in edges

    callers = query_graph("callers_of", imported, repo_root=str(tmp_path))
    assert callers["status"] == "ok"
    names = sorted(row["name"] for row in callers["results"])
    assert "inner" in names
    assert "inner_alias" in names
    assert "inner_local" in names
    assert "outer" not in names


# What the file itself binds ``helper`` to.
_FILE_LEVEL = [
    pytest.param("from a import helper\n", id="imported"),
    pytest.param("def helper():\n    return 0\n", id="defined"),
]
# (the inner import, what the call reaches: a file and a name, or None)
_INNER = [
    pytest.param("from b import helper", "b.py::helper", id="other-module"),
    pytest.param("from b import other as helper", "b.py::other", id="other-symbol"),
    pytest.param("from a import helper", "a.py::helper", id="same-as-top"),
    pytest.param("from extlib import helper", None, id="outside-the-repo"),
    pytest.param("import extlib as helper", None, id="whole-module"),
    pytest.param(
        "if FLAG:\n    from a import helper\nelse:\n    from b import helper",
        None, id="two-that-differ",
    ),
    pytest.param(
        "try:\n    from extlib import helper\nexcept ImportError:\n    from b import helper",
        "b.py::helper", id="fallback",
    ),
]
_SHAPES = [
    pytest.param(
        "def outer(helper):\n    def inner():\n{body}\n        return helper()\n"
        "    return inner\n",
        id="under-a-parameter",
    ),
    pytest.param(
        "def inner():\n{body}\n{pad}return helper()\n", id="plain-function",
    ),
    pytest.param(
        "def outer():\n{body}\n    def inner():\n        return helper()\n"
        "    return inner\n",
        id="import-one-scope-out",
    ),
]


@pytest.mark.parametrize("shape", _SHAPES)
@pytest.mark.parametrize(("inner", "reached"), _INNER)
@pytest.mark.parametrize("top", _FILE_LEVEL)
def test_the_call_reaches_what_the_inner_import_names(tmp_path, top, inner, reached, shape):
    for name in ("a.py", "b.py"):
        _write(
            tmp_path / name, "def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
        )
    pad = "        " if "helper):" in shape else "    "
    body = "\n".join(pad + line for line in inner.splitlines())
    app = _write(
        tmp_path / "app.py",
        f"{top}\n\nFLAG = True\n\n\n{shape.format(body=body, pad=pad)}",
    )
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        run_post_processing(store)
        rows = store._conn.execute(
            "SELECT target_qualified, confidence_tier, extra FROM edges "
            "WHERE kind = 'CALLS' AND source_qualified LIKE ?",
            (f"{app.as_posix()}::%inner",),
        ).fetchall()

    [(target, tier, extra)] = rows
    if reached is None:
        assert (target, tier) == ("helper", "UNRESOLVED")
        assert json.loads(extra)["unresolved_targets"] == []
    else:
        assert (target, tier) == ((tmp_path / reached).as_posix(), "EXTRACTED")


def test_an_inner_relative_import_is_read_from_its_own_package(tmp_path):
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "a.py", "def helper():\n    return 1\n")
    b = _write(tmp_path / "pkg" / "b.py", "def helper():\n    return 2\n")
    app = _write(
        tmp_path / "pkg" / "app.py",
        "from .a import helper\n\n\ndef run():\n    from .b import helper\n"
        "    return helper()\n",
    )

    [(target, extra)] = _calls(app)["run"]

    assert target == f"{b.as_posix()}::helper"
    assert "shadowed_bare_call" not in extra


_TOP_HELPERS = [
    pytest.param("from pkg.a import helper\n", id="top-in-repo"),
    pytest.param("from extlib import helper\n", id="top-outside"),
    pytest.param("def helper():\n    return 0\n", id="top-defined"),
]


@pytest.mark.parametrize("outer", ["", "helper"], ids=["no-parameter", "parameter"])
@pytest.mark.parametrize(
    ("inner", "reached"),
    [
        pytest.param("from pkg.b import helper", "src/pkg/b.py::helper", id="other-module"),
        pytest.param(
            "import pkg.a; from pkg import helper", "src/pkg/a.py::helper", id="its-package",
        ),
        pytest.param("from extlib import helper", None, id="outside-the-repo"),
        pytest.param("from pkg.b import other as helper", None, id="alias"),
    ],
)
@pytest.mark.parametrize("top", _TOP_HELPERS)
def test_a_src_layout_import_is_held_to_its_own_module(tmp_path, top, inner, reached, outer):
    """The parser does not find ``src/pkg`` from ``tests``; the finished graph does."""
    helper = "def helper():\n    return 1\n"
    _write(tmp_path / "src" / "pkg" / "__init__.py", "from .a import helper\n")
    _write(tmp_path / "src" / "pkg" / "a.py", helper)
    _write(tmp_path / "src" / "pkg" / "b.py", helper + "\n\ndef other():\n    return 2\n")
    app = _write(
        tmp_path / "tests" / "test_app.py",
        f"{top}\n\ndef outer({outer}):\n    def inner():\n"
        f"        {inner}\n        return helper()\n    return inner\n",
    )
    graph_dir = tmp_path / ".code-review-graph"
    graph_dir.mkdir()
    with GraphStore(graph_dir / "graph.db") as store:
        assert full_build(tmp_path, store)["errors"] == []
        run_post_processing(store)
        # Twice: a second pass must not move what the first one settled.
        run_post_processing(store)
        rows = store._conn.execute(
            "SELECT target_qualified, extra FROM edges "
            "WHERE kind = 'CALLS' AND source_qualified LIKE ?",
            (f"{app.as_posix()}::%inner",),
        ).fetchall()

    [(target, extra)] = rows
    if reached is None:
        assert target == "helper"
        assert json.loads(extra).get("unresolved_targets", []) == []
    else:
        assert target == (tmp_path / reached).as_posix()
        assert "unresolved_targets" not in json.loads(extra)


def test_a_test_covers_what_its_own_import_names(tmp_path):
    """TESTED_BY follows the call, and an update agrees with a new build."""
    for name in ("a", "b"):
        _write(tmp_path / "src" / "pkg" / f"{name}.py", "def helper():\n    return 1\n")
    _write(tmp_path / "src" / "pkg" / "__init__.py", "")
    test_file = _write(
        tmp_path / "tests" / "test_app.py",
        "from pkg.a import helper\n\n\ndef test_b():\n    from pkg.b import helper\n"
        "    assert helper()\n",
    )

    def tested(store: GraphStore) -> dict[str, set[str]]:
        return {
            name: {
                edge.target_qualified.rsplit("::", 1)[-1]
                for edge in store.get_edges_by_target(f"{path.as_posix()}::helper")
                + store.get_edges_by_source(f"{path.as_posix()}::helper")
                if edge.kind == "TESTED_BY"
            }
            for name, path in (
                (name, tmp_path / "src" / "pkg" / f"{name}.py") for name in ("a", "b")
            )
        }

    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        run_post_processing(store)
        assert tested(store) == {"a": set(), "b": {"test_b"}}

        test_file.write_text(
            test_file.read_text(encoding="utf-8").replace("pkg.b", "pkg.a"), encoding="utf-8",
        )
        incremental_update(tmp_path, store, changed_files=["tests/test_app.py"])
        run_post_processing(store)
        assert tested(store) == {"a": {"test_b"}, "b": set()}
