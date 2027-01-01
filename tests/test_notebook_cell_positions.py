"""Cell positions follow the exact source passed to each grammar."""

import json
from pathlib import Path

import pytest

from code_review_graph.parser import CellInfo, CodeParser


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_parse_notebook_cells_uses_actual_joined_lines(ending):
    cells = [
        CellInfo(cell_index=i, language="python", source=f"def f{i}(): pass{ending}")
        for i in (0, 2, 5)
    ]
    nodes, _ = CodeParser()._parse_notebook_cells(Path("a.ipynb"), cells, "python")
    assert [(n.name, n.extra.get("cell_index")) for n in nodes if n.kind == "Function"] == [
        ("f0", 0), ("f2", 2), ("f5", 5),
    ]


def test_mixed_language_offsets_never_claim_another_language():
    cells = [
        {"cell_type": "code", "source": "def first(): pass\n"},
        {"cell_type": "markdown", "source": "Notes"},
        {"cell_type": "code", "source": "%r\nsecond <- function(x) x\n"},
    ]
    nodes, _ = CodeParser().parse_bytes(Path("a.ipynb"), json.dumps({"cells": cells}).encode())
    assert {n.name: n.extra.get("cell_index") for n in nodes if n.kind == "Function"} == {
        "first": 0, "second": 2,
    }
