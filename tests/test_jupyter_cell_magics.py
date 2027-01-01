"""Jupyter language directives apply to the cell, including list sources."""

import json
from pathlib import Path

import pytest

from code_review_graph.parser import CodeParser


@pytest.mark.parametrize("source", [
    "%%sql\nSELECT * FROM warehouse.orders",
    ["%%sql\n", "SELECT * FROM warehouse.orders"],
    ["%%sql\nSELECT * FROM warehouse.orders"],
    "%sql SELECT * FROM warehouse.orders",
    "%sql\tSELECT * FROM warehouse.orders",
])
def test_parse_notebook_routes_sql(source):
    notebook = {"cells": [{"cell_type": "code", "source": source}]}
    _, edges = CodeParser()._parse_notebook(Path("book.ipynb"), json.dumps(notebook).encode())
    assert [e.target for e in edges if e.kind == "IMPORTS_FROM"] == ["warehouse.orders"]


@pytest.mark.parametrize("magic", ["%%bash", "%%sh", "%%html", "%%markdown"])
def test_non_python_cell_does_not_leak_definitions(magic):
    cells = [
        {"cell_type": "code", "source": f"{magic}\ndef ghost(): pass\n"},
        {"cell_type": "code", "source": "%%time\ndef real(): pass\n"},
    ]
    nodes, _ = CodeParser().parse_bytes(Path("a.ipynb"), json.dumps({"cells": cells}).encode())
    assert [n.name for n in nodes if n.kind == "Function"] == ["real"]
