"""Two SVG exports of one graph are the same file.

``export_svg`` draws with matplotlib, which puts two things in an SVG that
change on every run: the date, and a random salt in the ids of clip paths and
glyphs. The export now sets a fixed salt and leaves the date out. This ran
only in the opt-in ``exports`` suite before, as an expected failure.

matplotlib comes with the ``eval`` extra, which the default test job does not
install. So the first test here puts a stand-in for matplotlib in place and
checks the two settings the export hands over; it always runs. The second
draws a real picture twice. It is marked ``exports`` and runs only when the
run asks for that marker, as the ``opt-in-suites`` job does. That job
installs matplotlib, and the test fails there if matplotlib is missing.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from code_review_graph import exports
from code_review_graph.graph import GraphStore
from code_review_graph.parser import NodeInfo


def _store(path: Path) -> GraphStore:
    store = GraphStore(path)
    for index, name in enumerate(["alpha", "beta", "gamma"]):
        store.upsert_node(NodeInfo(
            kind="Function", name=name, file_path=f"m{index}.py", line_start=1,
            line_end=2, language="python", parent_name=None, params=None,
            return_type=None, modifiers=None, is_test=False, extra={},
        ))
    store.commit()
    return store


class _Seen:
    """What the export handed to the stand-in for matplotlib."""

    def __init__(self) -> None:
        self.rc: dict[str, Any] = {}
        self.savefig: dict[str, Any] = {}


def _stand_in_for_matplotlib(monkeypatch: pytest.MonkeyPatch) -> _Seen:
    seen = _Seen()

    class _Context:
        def __init__(self, rc: dict[str, Any]) -> None:
            seen.rc = dict(rc)

        def __enter__(self) -> None:
            return None

        def __exit__(self, *exc: object) -> None:
            return None

    class _Figure:
        def savefig(self, handle: Any, **kwargs: Any) -> None:
            seen.savefig = dict(kwargs)
            handle.write(b"<svg/>")

    class _Axes:
        def set_title(self, *args: Any, **kwargs: Any) -> None:
            return None

        def axis(self, *args: Any) -> None:
            return None

    matplotlib = types.ModuleType("matplotlib")
    matplotlib.use = lambda backend: None  # type: ignore[attr-defined]
    matplotlib.rc_context = _Context  # type: ignore[attr-defined]
    pyplot = types.ModuleType("matplotlib.pyplot")
    pyplot.subplots = lambda *a, **k: (_Figure(), _Axes())  # type: ignore[attr-defined]
    pyplot.close = lambda fig: None  # type: ignore[attr-defined]
    matplotlib.pyplot = pyplot  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "matplotlib", matplotlib)
    monkeypatch.setitem(sys.modules, "matplotlib.pyplot", pyplot)

    import networkx

    for name in ("draw_networkx_nodes", "draw_networkx_edges", "draw_networkx_labels"):
        monkeypatch.setattr(networkx, name, lambda *a, **k: None)
    return seen


def test_export_sets_a_fixed_salt_and_leaves_the_date_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    seen = _stand_in_for_matplotlib(monkeypatch)
    store = _store(tmp_path / "graph.db")
    try:
        out = exports.export_svg(store, tmp_path / "graph.svg")
    finally:
        store.close()
    assert out.read_bytes() == b"<svg/>"
    assert seen.rc == {"text.parse_math": False, "svg.hashsalt": "code-review-graph"}
    assert seen.savefig == {
        "format": "svg", "bbox_inches": "tight", "dpi": 150, "metadata": {"Date": None},
    }


@pytest.mark.exports
def test_two_real_exports_are_the_same_bytes(tmp_path: Path, request):
    if "exports" not in (request.config.getoption("markexpr") or ""):
        pytest.skip(
            "draws with matplotlib, which the default run does not install. Run: "
            "uv run --python 3.13 --with matplotlib python -m pytest "
            "tests/test_svg_export_is_the_same_each_run.py -m exports -q"
        )
    store = _store(tmp_path / "graph.db")
    try:
        first = exports.export_svg(store, tmp_path / "a.svg").read_bytes()
        second = exports.export_svg(store, tmp_path / "b.svg").read_bytes()
    finally:
        store.close()
    assert first == second
    assert first.startswith(b"<?xml")
    assert b"<dc:date>" not in first
    assert b"<svg" in first and b"alpha" in first
