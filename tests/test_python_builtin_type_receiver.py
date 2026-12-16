from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools import query_graph


@pytest.mark.parametrize(
    "annotation",
    ["type[Pool]", "'type[Pool]'", "type[Pool] | None", "Optional[type[Pool]]"],
)
def test_class_typed_parameter_targets_class_method(tmp_path: Path, annotation: str) -> None:
    source = tmp_path / "pool.py"
    source.write_text(
        "from typing import Optional\n"
        "class Pool:\n"
        "    @classmethod\n"
        "    def create(cls): ...\n"
        f"def run(cls: {annotation}):\n"
        "    if cls is not None:\n"
        "        cls.create()\n",
        encoding="utf-8",
    )
    assert "run" in _callers(tmp_path, source)


def _callers(tmp_path: Path, source: Path) -> set[str]:
    store = GraphStore(tmp_path / ".code-review-graph" / "graph.db")
    try:
        full_build(tmp_path, store)
        run_post_processing(store)
    finally:
        store.close()
    result = query_graph(
        pattern="callers_of", target=f"{source.resolve().as_posix()}::Pool.create",
        repo_root=str(tmp_path), detail_level="standard",
    )
    assert result["status"] == "ok"
    return {item["name"] for item in result["results"]}


def test_class_typed_factory_return_targets_class_method(tmp_path: Path) -> None:
    source = tmp_path / "pool.py"
    source.write_text(
        "from __future__ import annotations\n"
        "class Pool:\n"
        "    @classmethod\n"
        "    def create(cls): ...\n"
        "def factory() -> type[Pool]: ...\n"
        "def run():\n"
        "    cls = factory()\n"
        "    cls.create()\n",
        encoding="utf-8",
    )
    assert "run" in _callers(tmp_path, source)


def test_shadowed_type_does_not_resolve_to_its_generic_argument(tmp_path: Path) -> None:
    source = tmp_path / "pool.py"
    source.write_text(
        "from __future__ import annotations\n"
        "class Pool:\n"
        "    def create(self): ...\n"
        "class type:\n"
        "    def create(self): ...\n"
        "def run(value: type[Pool]):\n"
        "    value.create()\n",
        encoding="utf-8",
    )
    assert "run" not in _callers(tmp_path, source)


def test_imported_type_does_not_resolve_to_its_generic_argument(tmp_path: Path) -> None:
    (tmp_path / "custom.py").write_text(
        "class Box:\n    def create(self): ...\n", encoding="utf-8",
    )
    source = tmp_path / "pool.py"
    source.write_text(
        "from __future__ import annotations\n"
        "from custom import Box as type\n"
        "class Pool:\n"
        "    def create(self): ...\n"
        "def run(value: type[Pool]):\n"
        "    value.create()\n",
        encoding="utf-8",
    )
    assert "run" not in _callers(tmp_path, source)


@pytest.mark.parametrize("binding", [
    "type = object", "def shadow(type): pass", "from other import *",
])
def test_ambiguous_builtin_type_is_not_used_for_factory_return(
    tmp_path: Path, binding: str,
) -> None:
    source = tmp_path / "pool.py"
    source.write_text(
        "from __future__ import annotations\n"
        "class Pool:\n"
        "    @classmethod\n"
        "    def create(cls): ...\n"
        f"{binding}\n"
        "def factory() -> type[Pool]: ...\n"
        "def run():\n"
        "    value = factory()\n"
        "    value.create()\n",
        encoding="utf-8",
    )
    assert "run" not in _callers(tmp_path, source)


@pytest.mark.parametrize("annotation", ["type[Pool | Rival]", "type[Pool] | type[Rival]"])
def test_class_union_does_not_choose_first_target(tmp_path: Path, annotation: str) -> None:
    source = tmp_path / "pool.py"
    source.write_text(
        "from __future__ import annotations\n"
        "class Pool:\n    def create(self): ...\n"
        "class Rival:\n    def create(self): ...\n"
        f"def run(value: {annotation}):\n    value.create()\n",
        encoding="utf-8",
    )
    assert "run" not in _callers(tmp_path, source)


def test_imported_factory_does_not_inherit_callers_builtin_assumption(tmp_path: Path) -> None:
    (tmp_path / "factory.py").write_text(
        "from __future__ import annotations\n"
        "class type: pass\n"
        "def factory() -> type[Pool]: ...\n",
        encoding="utf-8",
    )
    source = tmp_path / "pool.py"
    source.write_text(
        "from __future__ import annotations\n"
        "from factory import factory\n"
        "class Pool:\n    def create(self): ...\n"
        "def control(value: type[Pool]): pass\n"
        "def run():\n    value = factory()\n    value.create()\n",
        encoding="utf-8",
    )
    assert "run" not in _callers(tmp_path, source)
