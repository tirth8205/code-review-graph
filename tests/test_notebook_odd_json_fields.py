"""A notebook whose JSON has null or odd-typed fields still parses.

PR #1265. ``_parse_notebook`` read ``nb.get("metadata", {}).get(...)``, which
gives ``None``, not ``{}``, when the key is there but holds ``null``. So a
notebook with ``"kernelspec": null``, ``"metadata": null`` or ``"cells": null``,
or whose top level was not a JSON object, raised ``AttributeError``. The build
then logged a parse error and left the file out of the graph, and an update
kept the file's old rows. The parser now treats any field of the wrong type as
missing. A cell ``source`` that is neither a string nor a list of strings is
treated the same way.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from code_review_graph.parser import CodeParser
from code_review_graph.tools.build import build_or_update_graph

CODE_CELL = {"cell_type": "code", "source": ["def kept():\n", "    return 1\n"]}


def _parse(nb: object) -> tuple[list, list]:
    return CodeParser().parse_bytes(Path("nb.ipynb"), json.dumps(nb).encode("utf-8"))


def _functions(nodes: list) -> list[str]:
    return sorted(n.name for n in nodes if n.kind == "Function")


def _file_language(nodes: list) -> str:
    files = [n for n in nodes if n.kind == "File"]
    assert len(files) == 1, nodes
    return files[0].language


class TestMetadata:
    @pytest.mark.parametrize(
        "metadata",
        [
            pytest.param(None, id="metadata-null"),
            pytest.param([], id="metadata-list"),
            pytest.param({"kernelspec": None}, id="kernelspec-null"),
            pytest.param({"kernelspec": "python3"}, id="kernelspec-string"),
            pytest.param({"language_info": None}, id="language-info-null"),
            pytest.param({"kernelspec": None, "language_info": None}, id="both-null"),
            pytest.param({"kernelspec": {"language": 5}}, id="language-number"),
        ],
    )
    def test_odd_metadata_falls_back_to_python(self, metadata):
        nodes, _ = _parse({"metadata": metadata, "cells": [CODE_CELL]})
        assert _file_language(nodes) == "python"
        assert _functions(nodes) == ["kept"]

    def test_null_kernelspec_still_reads_language_info(self):
        nb = {
            "metadata": {"kernelspec": None, "language_info": {"name": "R"}},
            "cells": [{"cell_type": "code", "source": ["f <- function(x) x\n"]}],
        }
        nodes, _ = _parse(nb)
        assert _file_language(nodes) == "r"
        assert _functions(nodes) == ["f"]

    def test_null_kernelspec_does_not_widen_the_supported_kernels(self):
        nb = {
            "metadata": {"kernelspec": None, "language_info": {"name": "scala"}},
            "cells": [CODE_CELL],
        }
        assert _parse(nb) == ([], [])

    @pytest.mark.parametrize(
        "language",
        [
            pytest.param(5, id="number"),
            pytest.param(["x"], id="list"),
            pytest.param("", id="empty"),
        ],
    )
    def test_a_kernelspec_language_that_is_not_text_falls_back_to_language_info(
        self, language,
    ):
        nb = {
            "metadata": {"kernelspec": {"language": language}, "language_info": {"name": "R"}},
            "cells": [{"cell_type": "code", "source": ["f <- function(x) x\n"]}],
        }
        nodes, _ = _parse(nb)
        assert _file_language(nodes) == "r"
        assert _functions(nodes) == ["f"]

    def test_a_kernelspec_language_that_is_not_text_still_rejects_scala(self):
        nb = {
            "metadata": {"kernelspec": {"language": 5}, "language_info": {"name": "scala"}},
            "cells": [CODE_CELL],
        }
        assert _parse(nb) == ([], [])


class TestTopLevel:
    @pytest.mark.parametrize(
        "nb",
        [
            pytest.param([], id="list"),
            pytest.param(None, id="null"),
            pytest.param("notebook", id="string"),
            pytest.param(42, id="number"),
        ],
    )
    def test_a_top_level_that_is_not_an_object_gives_nothing(self, nb):
        assert _parse(nb) == ([], [])


class TestCells:
    @pytest.mark.parametrize(
        "cells",
        [
            pytest.param(None, id="null"),
            pytest.param({"a": 1}, id="object"),
            pytest.param("cells", id="string"),
        ],
    )
    def test_cells_that_are_not_a_list_leave_just_the_file(self, cells):
        nodes, edges = _parse({"metadata": {}, "cells": cells})
        assert [n.kind for n in nodes] == ["File"]
        assert edges == []

    def test_cells_that_are_not_objects_are_skipped(self):
        nodes, _ = _parse({"metadata": {}, "cells": [None, 1, "x", [], CODE_CELL]})
        assert _functions(nodes) == ["kept"]

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param(None, id="null"),
            pytest.param(5, id="number"),
            pytest.param({"a": "def nope(): pass\n"}, id="object"),
        ],
    )
    def test_a_source_that_is_not_text_skips_that_cell(self, source):
        bad = {"cell_type": "code", "source": source}
        nodes, _ = _parse({"metadata": {}, "cells": [bad, CODE_CELL]})
        assert _functions(nodes) == ["kept"]

    @pytest.mark.parametrize(
        "lines",
        [
            pytest.param([None, "def other():\n", "    return 2\n"], id="null-first"),
            pytest.param(["def other():\n", 7, "    return 2\n"], id="number-inside"),
            pytest.param(["def other():\n", "    return 2\n", {}], id="object-last"),
        ],
    )
    def test_source_entries_that_are_not_text_are_dropped(self, lines):
        cell = {"cell_type": "code", "source": lines}
        nodes, _ = _parse({"metadata": {}, "cells": [cell, CODE_CELL]})
        assert _functions(nodes) == ["kept", "other"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
class TestGraph:
    """The build stores the notebook, and an update replaces its old rows."""

    @staticmethod
    def _git(repo: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=str(repo), check=True, capture_output=True, timeout=30,
        )

    @staticmethod
    def _notebook_functions(repo: Path) -> list[str]:
        db = sqlite3.connect(str(repo / ".code-review-graph" / "graph.db"))
        try:
            rows = db.execute(
                "SELECT name FROM nodes WHERE kind = 'Function' AND file_path LIKE ?",
                ("%.ipynb",),
            ).fetchall()
        finally:
            db.close()
        return sorted(name for (name,) in rows)

    def test_build_and_update_keep_the_notebook(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        self._git(repo, "config", "user.email", "test@example.com")
        self._git(repo, "config", "user.name", "Test")
        (repo / ".gitignore").write_text(".code-review-graph/\n", encoding="utf-8")
        (repo / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
        nb = {"metadata": {"kernelspec": None}, "cells": [CODE_CELL]}
        (repo / "nb.ipynb").write_text(json.dumps(nb), encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-q", "-m", "first")

        built = build_or_update_graph(
            full_rebuild=True, repo_root=str(repo), postprocess="none",
        )
        assert built["status"] == "ok", built
        assert built["errors"] == []
        assert self._notebook_functions(repo) == ["kept"]

        renamed = {"cell_type": "code", "source": ["def renamed():\n", "    return 1\n"]}
        nb = {"metadata": None, "cells": [renamed]}
        (repo / "nb.ipynb").write_text(json.dumps(nb), encoding="utf-8")
        self._git(repo, "commit", "-q", "-am", "second")

        updated = build_or_update_graph(
            full_rebuild=False, repo_root=str(repo), postprocess="none",
        )
        assert updated["status"] == "ok", updated
        assert updated["errors"] == []
        assert self._notebook_functions(repo) == ["renamed"]
