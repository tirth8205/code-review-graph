"""An importer whose call Jedi resolved is parsed again after any edit.

An edit inside a function changes nothing its importers read, so an update
leaves them alone. Jedi is the exception: it follows what a function returns
into its body, so an edge it made may now be wrong. That holds for a graph
built with Jedi and updated without it, so these tests write Jedi's mark on the
edge by hand and run with or without the ``enrichment`` extra.

Found by removing the exception and seeing no test fail where Jedi is not
installed; there is no public issue number.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "lib.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (root / "app.py").write_text(
        "from lib import helper\n\ndef run():\n    return helper()\n", encoding="utf-8"
    )
    for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "first"]):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return root


@pytest.fixture
def store(repo: Path, tmp_path: Path) -> Iterator[GraphStore]:
    with GraphStore(tmp_path / "graph.db") as opened:
        full_build(repo, opened, enrich=False)
        yield opened


def _mark_calls_as_from_jedi(store: GraphStore) -> int:
    changed = store._conn.execute(
        "UPDATE edges SET extra = ? WHERE kind = 'CALLS' AND source_qualified LIKE '%app.py::run'",
        (json.dumps({"call_resolution": "jedi"}),),
    ).rowcount
    store.commit()
    return changed


def _edit_inside_helper(repo: Path, store: GraphStore) -> list[str]:
    (repo / "lib.py").write_text("def helper():\n    return 2\n", encoding="utf-8")
    result = incremental_update(repo, store, changed_files=["lib.py"], enrich=False)
    assert result["changed_files"] == ["lib.py"]
    return sorted(result["dependent_files"])


def test_an_edit_inside_a_function_leaves_other_importers_alone(repo, store) -> None:
    assert _edit_inside_helper(repo, store) == []


def test_an_importer_with_a_jedi_call_is_parsed_again(repo, store) -> None:
    assert _mark_calls_as_from_jedi(store) == 1
    assert store.has_jedi_calls_in([str(repo / "app.py")])

    assert _edit_inside_helper(repo, store) == ["app.py"]

    # The old edge is gone, and the plain one that replaces it has no mark.
    assert not store.has_jedi_calls_in([str(repo / "app.py")])
    calls = [
        edge.target_qualified.rsplit("::", 1)[-1]
        for edge in store.get_edges_by_source(f"{repo / 'app.py'}::run")
        if edge.kind == "CALLS"
    ]
    assert calls == ["helper"]
