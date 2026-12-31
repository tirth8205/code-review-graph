"""A Python module imported under a capitalised name is still a module."""

from __future__ import annotations

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.tools import query_graph

_MODULE = "def load():\n    return {}\n"
_CLASS = "class Settings:\n    @staticmethod\n    def load():\n        return {}\n"


def _callers_of_load(root, files: dict[str, str], target: str) -> set[str]:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    store = GraphStore(root / ".code-review-graph" / "graph.db")
    try:
        full_build(root, store)
    finally:
        store.close()
    file, _, symbol = target.partition("::")
    found = query_graph(
        pattern="callers_of",
        target=f"{(root / file).resolve().as_posix()}::{symbol}",
        repo_root=str(root),
    )
    assert found["status"] == "ok", found
    return {result["name"] for result in found["results"]}


@pytest.mark.parametrize(("module", "statement", "receiver"), [
    ("util", "from pkg import util as Util", "Util"),
    ("util", "from pkg import util as U", "U"),
    ("util", "from . import util as Util", "Util"),
    ("Settings", "from pkg import Settings", "Settings"),
    ("util", "from pkg import util as uu", "uu"),
])
def test_a_call_through_a_module_alias_reaches_the_module(
    tmp_path, module, statement, receiver,
):
    callers = _callers_of_load(tmp_path, {
        "pkg/__init__.py": "",
        f"pkg/{module}.py": _MODULE,
        "pkg/app.py": f"{statement}\n\n\ndef caller():\n    return {receiver}.load()\n",
    }, f"pkg/{module}.py::load")
    assert callers == {"caller"}


@pytest.mark.parametrize("init", [
    "from .Settings import Settings\n",
    "from .Settings import *\n",
    "try:\n    from .Settings import Settings\nexcept ImportError:\n    pass\n",
])
def test_a_class_reexported_under_its_module_name_stays_a_class(tmp_path, init):
    callers = _callers_of_load(tmp_path, {
        "pkg/__init__.py": init,
        "pkg/Settings.py": _CLASS,
        "app.py": "from pkg import Settings\n\n\ndef caller():\n    return Settings.load()\n",
    }, "pkg/Settings.py::Settings.load")
    assert callers == {"caller"}


def test_a_later_class_import_replaces_a_module_alias(tmp_path):
    callers = _callers_of_load(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/util.py": _MODULE,
        "pkg/config.py": _CLASS,
        "app.py": (
            "from pkg import util as Conf\n"
            "from pkg.config import Settings as Conf\n\n\n"
            "def caller():\n    return Conf.load()\n"
        ),
    }, "pkg/config.py::Settings.load")
    assert callers == {"caller"}
