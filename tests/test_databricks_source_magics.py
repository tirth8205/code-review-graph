"""Databricks source exports can put code on the directive line."""

from pathlib import Path

import pytest

from code_review_graph.parser import CodeParser

HEADER = "# Databricks notebook source\n"


@pytest.mark.parametrize("body", [
    "# MAGIC %python\n# MAGIC def load(): return 1",
    "# MAGIC %python def load(): return 1",
    "# MAGIC %python\r\n# MAGIC\r\n# MAGIC def load(): return 1",
])
def test_parse_databricks_py_notebook_recovers_explicit_python(body):
    nodes, _ = CodeParser()._parse_databricks_py_notebook(
        Path("export.py"), (HEADER + body).encode(),
    )
    assert [n.name for n in nodes if n.kind == "Function"] == ["load"]


def test_inline_sql_and_magic_prefix_collisions():
    source = HEADER + (
        "# MAGIC %sql SELECT * FROM events\n"
        "# COMMAND ----------\n"
        "# MAGIC %sqlalchemy\n# MAGIC SELECT * FROM wrong\n"
        "# COMMAND ----------\n"
        "# MAGIC %sql\n# MAGIC\n# MAGIC SELECT * FROM users"
    )
    _, edges = CodeParser().parse_bytes(Path("export.py"), source.encode())
    assert [e.target for e in edges if e.kind == "IMPORTS_FROM"] == ["events", "users"]
