"""``get_impact_radius(targets=[...])``: a blast radius that starts from symbols.

"What breaks if X changes" is asked about a function or a class far more often
than about a whole file. ``targets`` takes qualified names or plain names. A
plain name that several symbols share, or that none has, is never guessed: the
answer lists the candidates, carries a ``confidence`` note, and works out no
radius. A symbol that is everything in its file gives exactly the file's radius.

Added in PR #1345.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph import cli, graph, hints, main
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.tools import analysis_tools, query
from code_review_graph.uncertainty import (
    MAX_CONFIDENCE_CHARS,
    ambiguous_targets_note,
    empty_impact_confidence,
)

_FILES = {
    "pkg/__init__.py": "",
    # One symbol, so a radius from it must equal the radius from the file.
    "pkg/one.py": "def only(x):\n    return x + 1\n",
    "pkg/many.py": (
        "class Shape:\n"
        "    def area(self):\n"
        "        return 1\n"
        "\n"
        "    def grow(self):\n"
        "        return self.area() + 1\n"
        "\n"
        "\n"
        "def helper(v):\n"
        "    return v * 2\n"
        "\n"
        "\n"
        "def standalone():\n"
        "    return 3\n"
    ),
    "pkg/use.py": (
        "from pkg.one import only\n"
        "from pkg.many import helper\n"
        "\n"
        "\n"
        "def use_only(v):\n"
        "    return only(v)\n"
        "\n"
        "\n"
        "def use_helper(v):\n"
        "    return helper(v)\n"
        "\n"
        "\n"
        "def outer(v):\n"
        "    return use_only(v)\n"
    ),
    "pkg/mod.py": "import pkg.one\n\n\ndef via_module(v):\n    return pkg.one.only(v)\n",
    # Two real symbols share this name.
    "pkg/a.py": "def run():\n    return 1\n",
    "pkg/b.py": "def run():\n    return 2\n",
    "tests/__init__.py": "",
    "tests/test_one.py": (
        "from pkg.one import only\n\n\ndef test_only():\n    assert only(1) == 2\n"
    ),
}


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("impact-symbols").resolve()
    # Written an hour before the build, so a build stamped in the same second
    # never reads the files as changed after it.
    written = time.time() - 3600
    for relative, text in _FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (written, written))
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()
    return root


def _qns(rows: list[dict]) -> set[str]:
    return {row["qualified_name"] for row in rows}


def _qn(root: Path, relative: str, symbol: str) -> str:
    return f"{(root / relative).as_posix()}::{symbol}"


@pytest.fixture(params=["sql", "networkx"])
def engine(request, monkeypatch) -> str:
    """Run a case under both impact engines; they must agree."""
    monkeypatch.setattr(graph, "BFS_ENGINE", request.param)
    return request.param


class TestOneSymbolFileMatchesTheFile:
    @pytest.mark.parametrize("target", ["only", "pkg/one.py::only"])
    def test_same_radius_as_the_file(self, repo, engine, target):
        by_file = query.get_impact_radius(changed_files=["pkg/one.py"], repo_root=str(repo))
        by_symbol = query.get_impact_radius(targets=[target], repo_root=str(repo))

        assert by_symbol["status"] == "ok"
        assert by_file["impacted_nodes"], "fixture lost the callers of only()"
        assert _qns(by_symbol["impacted_nodes"]) == _qns(by_file["impacted_nodes"])
        assert _qns(by_symbol["changed_nodes"]) == _qns(by_file["changed_nodes"])
        assert set(by_symbol["impacted_files"]) == set(by_file["impacted_files"])
        assert by_symbol["total_impacted"] == by_file["total_impacted"]
        assert {
            row["qualified_name"]: row.get("impact_score")
            for row in by_symbol["impacted_nodes"]
        } == {
            row["qualified_name"]: row.get("impact_score")
            for row in by_file["impacted_nodes"]
        }
        assert by_symbol["risk"] == by_file["risk"]
        assert by_symbol["targets"] == [_qn(repo, "pkg/one.py", "only")]

    def test_compact_lists_the_same_files(self, repo):
        by_file = query.get_impact_radius(
            changed_files=["pkg/one.py"], repo_root=str(repo), detail_level="compact",
        )
        by_symbol = query.get_impact_radius(
            targets=["only"], repo_root=str(repo), detail_level="compact",
        )

        assert set(by_symbol["impacted_files"]) == set(by_file["impacted_files"])
        assert by_symbol["total_impacted"] == by_file["total_impacted"]
        # Repository-relative, like the rest of compact mode, and still usable.
        assert by_symbol["targets"] == ["pkg/one.py::only"]
        assert str(repo) not in json.dumps(by_symbol)
        again = query.get_impact_radius(
            targets=by_symbol["targets"], repo_root=str(repo), detail_level="compact",
        )
        assert again["impacted_files"] == by_symbol["impacted_files"]

    def test_a_file_path_target_is_the_file(self, repo):
        by_file = query.get_impact_radius(changed_files=["pkg/one.py"], repo_root=str(repo))
        by_target = query.get_impact_radius(targets=["pkg/one.py"], repo_root=str(repo))

        assert _qns(by_target["impacted_nodes"]) == _qns(by_file["impacted_nodes"])


class TestSymbolInASharedFile:
    def test_only_that_symbol_is_seeded(self, repo, engine):
        result = query.get_impact_radius(targets=["helper"], repo_root=str(repo))

        assert result["status"] == "ok"
        assert _qns(result["changed_nodes"]) == {_qn(repo, "pkg/many.py", "helper")}
        impacted = _qns(result["impacted_nodes"])
        assert _qn(repo, "pkg/use.py", "use_helper") in impacted
        # The file's importers may import another symbol from it, and the
        # file's other symbols are not changed by changing this one.
        assert (repo / "pkg/use.py").as_posix() not in impacted
        assert _qn(repo, "pkg/many.py", "standalone") not in impacted
        assert _qn(repo, "pkg/use.py", "use_only") not in impacted

    def test_narrower_than_the_file(self, repo):
        by_file = query.get_impact_radius(changed_files=["pkg/many.py"], repo_root=str(repo))
        by_symbol = query.get_impact_radius(targets=["helper"], repo_root=str(repo))

        assert _qns(by_symbol["impacted_nodes"]) < _qns(by_file["impacted_nodes"])

    def test_a_class_brings_its_methods(self, repo):
        result = query.get_impact_radius(targets=["Shape"], repo_root=str(repo))

        assert _qns(result["changed_nodes"]) >= {
            _qn(repo, "pkg/many.py", "Shape"),
            _qn(repo, "pkg/many.py", "Shape.area"),
            _qn(repo, "pkg/many.py", "Shape.grow"),
        }
        assert _qn(repo, "pkg/many.py", "helper") not in _qns(result["changed_nodes"])

    def test_two_hops_reach_callers_of_callers(self, repo):
        result = query.get_impact_radius(targets=["only"], repo_root=str(repo), max_depth=2)

        assert _qn(repo, "pkg/use.py", "outer") in _qns(result["impacted_nodes"])
        assert _qn(repo, "tests/test_one.py", "test_only") in _qns(result["impacted_nodes"])

    def test_nothing_depends_on_it(self, repo):
        result = query.get_impact_radius(targets=["standalone"], repo_root=str(repo))

        assert result["status"] == "ok"
        assert result["total_impacted"] == 0
        assert result["risk"] == "low"
        # Python's own blind spot outranks the plain wording here.
        assert "callers can be missing" in result["confidence"]
        assert len(result["confidence"]) <= MAX_CONFIDENCE_CHARS

    def test_empty_note_names_the_targets(self, repo):
        store = GraphStore(get_db_path(repo))
        try:
            note = empty_impact_confidence(
                store, repo, [], [(repo / "pkg/many.py").as_posix()], None,
                subject="targets",
            )
        finally:
            store.close()

        assert note is not None
        assert note.startswith("targets are indexed")

    def test_with_changed_files_both_are_seeded(self, repo):
        result = query.get_impact_radius(
            changed_files=["pkg/a.py"], targets=["helper"], repo_root=str(repo),
        )

        changed = _qns(result["changed_nodes"])
        assert _qn(repo, "pkg/a.py", "run") in changed
        assert _qn(repo, "pkg/many.py", "helper") in changed
        assert result["summary"].startswith("Blast radius for 1 changed file(s) and 1 target(s)")

    def test_targets_do_not_read_git(self, repo, monkeypatch):
        def unexpected(*_args, **_kwargs):
            raise AssertionError("targets alone must not look for changed files")

        monkeypatch.setattr(query, "discover_review_changes", unexpected)
        result = query.get_impact_radius(targets=["only"], repo_root=str(repo))

        assert result["status"] == "ok"
        assert result["changed_files"] == []

    def test_minimal_names_the_targets(self, repo):
        result = query.get_impact_radius(
            targets=["only"], repo_root=str(repo), detail_level="minimal",
        )

        assert result["targets"] == [_qn(repo, "pkg/one.py", "only")]
        assert result["summary"].startswith("Blast radius for 1 target(s)")
        assert "use_only" in result["key_entities"]


class TestUnclearTargetsAreNotGuessed:
    def test_a_shared_name_lists_candidates_and_no_radius(self, repo):
        result = query.get_impact_radius(targets=["run"], repo_root=str(repo))

        assert result["status"] == "ambiguous"
        assert "impacted_nodes" not in result
        assert "impacted_files" not in result
        (entry,) = result["unresolved_targets"]
        assert entry["target"] == "run"
        assert entry["match"] == "ambiguous"
        assert entry["candidate_count"] == 2
        assert {row["qualified_name"] for row in entry["candidates"]} == {
            _qn(repo, "pkg/a.py", "run"), _qn(repo, "pkg/b.py", "run"),
        }
        assert entry["candidates_truncated"] is False
        note = result["confidence"]
        assert "'run' matches 2 symbols" in note
        assert "no radius was guessed" in note
        assert len(note) <= MAX_CONFIDENCE_CHARS

    def test_a_candidate_sent_back_resolves(self, repo):
        first = query.get_impact_radius(targets=["run"], repo_root=str(repo))
        chosen = first["unresolved_targets"][0]["candidates"][0]["qualified_name"]

        again = query.get_impact_radius(targets=[chosen], repo_root=str(repo))

        assert again["status"] == "ok"
        assert again["targets"] == [chosen]

    def test_one_unclear_target_stops_the_others(self, repo):
        result = query.get_impact_radius(targets=["only", "run"], repo_root=str(repo))

        assert result["status"] == "ambiguous"
        assert result["resolved_targets"] == [_qn(repo, "pkg/one.py", "only")]
        assert [entry["target"] for entry in result["unresolved_targets"]] == ["run"]
        assert "impacted_nodes" not in result

    def test_an_unknown_name_is_not_found(self, repo):
        result = query.get_impact_radius(
            targets=["no_such_symbol_anywhere"], repo_root=str(repo),
        )

        assert result["status"] == "not_found"
        (entry,) = result["unresolved_targets"]
        assert entry["match"] == "not_found"
        assert entry["candidates"] == []
        assert "no_such_symbol_anywhere" in result["confidence"]
        assert len(result["confidence"]) <= MAX_CONFIDENCE_CHARS

    def test_a_close_name_is_offered_not_used(self, repo):
        result = query.get_impact_radius(targets=["standalon"], repo_root=str(repo))

        assert result["status"] == "not_found"
        (entry,) = result["unresolved_targets"]
        assert entry["match"] == "not_found"
        assert _qn(repo, "pkg/many.py", "standalone") in {
            row["qualified_name"] for row in entry["candidates"]
        }

    def test_minimal_candidates_are_short(self, repo):
        result = query.get_impact_radius(
            targets=["run"], repo_root=str(repo), detail_level="minimal",
        )

        for row in result["unresolved_targets"][0]["candidates"]:
            assert set(row) == {"qualified_name", "kind"}

    def test_the_list_of_unclear_targets_is_bounded(self, repo, monkeypatch):
        monkeypatch.setattr(query, "_MAX_UNRESOLVED_TARGETS_SHOWN", 2)
        monkeypatch.setattr(query, "_MAX_TARGET_CANDIDATES_STANDARD", 1)
        names = ["run", "missing_one", "missing_two", "missing_three"]

        result = query.get_impact_radius(targets=names, repo_root=str(repo))

        assert result["status"] == "ambiguous"
        assert len(result["unresolved_targets"]) == 2
        assert result["unresolved_target_count"] == 4
        assert result["unresolved_targets_truncated"] is True
        first = result["unresolved_targets"][0]
        assert len(first["candidates"]) == 1
        assert first["candidates_truncated"] is True
        assert "1 more target(s) are unclear" in result["summary"]

    def test_names_are_sanitised(self, repo):
        result = query.get_impact_radius(targets=["bad\x00name‮"], repo_root=str(repo))

        text = json.dumps(result)
        assert "\\u0000" not in text
        assert "‮" not in result["unresolved_targets"][0]["target"]


@pytest.fixture(scope="module")
def shadowed(tmp_path_factory) -> Path:
    """A real ``compute`` and a test helper of the same name."""
    root = tmp_path_factory.mktemp("impact-shadowed").resolve()
    files = {
        "src/__init__.py": "",
        "src/core.py": "def compute():\n    return 1\n",
        "src/use.py": (
            "from src.core import compute\n\n\ndef use():\n    return compute()\n"
        ),
        "tests/__init__.py": "",
        "tests/test_core.py": (
            "def compute():\n    return 0\n\n\n"
            "def test_compute():\n    assert compute() == 0\n"
        ),
    }
    written = time.time() - 3600
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        os.utime(path, (written, written))
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()
    return root


class TestSameNamedTests:
    @pytest.mark.parametrize("detail_level", ["standard", "minimal", "compact"])
    def test_every_mode_says_tests_were_skipped(self, shadowed, detail_level):
        result = query.get_impact_radius(
            targets=["compute"], repo_root=str(shadowed), detail_level=detail_level,
        )

        assert result["status"] == "ok"
        assert result["targets"][0].endswith("src/core.py::compute")
        assert "Skipped 1 same-named test symbol(s) for the targets" in result["summary"]


class TestValidation:
    @pytest.mark.parametrize("targets", [["  "], [""], "only", [3], {"only": 1}])
    def test_bad_targets_are_refused(self, repo, targets):
        with pytest.raises(ValueError, match="targets"):
            query.get_impact_radius(targets=targets, repo_root=str(repo))

    @pytest.mark.parametrize("empty", [[], ()])
    def test_an_empty_list_counts_as_not_given(self, repo, empty):
        """MCP clients often send [] for a list they do not use."""
        by_file = query.get_impact_radius(changed_files=["pkg/one.py"], repo_root=str(repo))
        with_empty = query.get_impact_radius(
            changed_files=["pkg/one.py"], targets=empty, repo_root=str(repo),
        )

        assert with_empty["status"] == "ok"
        assert "targets" not in with_empty
        assert with_empty["summary"] == by_file["summary"]
        assert _qns(with_empty["impacted_nodes"]) == _qns(by_file["impacted_nodes"])

    def test_an_empty_list_alone_looks_for_changed_files(self, repo, monkeypatch):
        asked: list[str] = []

        def discover(root, base):
            asked.append(base)
            return ["pkg/one.py"], base

        monkeypatch.setattr(query, "discover_review_changes", discover)
        result = query.get_impact_radius(targets=[], repo_root=str(repo))

        assert asked == ["HEAD~1"]
        assert result["status"] == "ok"
        assert result["changed_files"] == ["pkg/one.py"]

    def test_too_many_targets_are_refused(self, repo):
        names = [f"name_{i}" for i in range(query._MAX_IMPACT_TARGETS + 1)]
        with pytest.raises(ValueError, match="at most"):
            query.get_impact_radius(targets=names, repo_root=str(repo))

    def test_repeats_count_once(self, repo):
        names = ["only"] * (query._MAX_IMPACT_TARGETS + 5)
        result = query.get_impact_radius(targets=names, repo_root=str(repo))

        assert result["targets"] == [_qn(repo, "pkg/one.py", "only")]


class TestEntryPoints:
    def test_mcp_tool_passes_targets(self, repo):
        result = asyncio.run(main.get_impact_radius_tool(
            targets=["only"], repo_root=str(repo), detail_level="compact",
        ))

        assert result["status"] == "ok"
        assert result["targets"] == ["pkg/one.py::only"]

    def test_mcp_tool_answers_ambiguity(self, repo):
        result = asyncio.run(main.get_impact_radius_tool(
            targets=["run"], repo_root=str(repo),
        ))

        assert result["status"] == "ambiguous"

    def test_cli_runs_targets(self, repo, capsys):
        argv = ["code-review-graph", "impact", "--targets", "only", "--repo", str(repo)]
        with patch.object(sys, "argv", argv):
            cli.main()

        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "ok"
        assert result["targets"] == [_qn(repo, "pkg/one.py", "only")]

    def test_cli_forwards_targets(self, tmp_path, monkeypatch, capsys):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".git").mkdir()
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "graph.db").touch()
        monkeypatch.setenv("CRG_DATA_DIR", str(data_dir))
        argv = [
            "code-review-graph", "impact", "--targets", "a.py::f", "g", "--repo", str(repo),
        ]
        with patch.object(sys, "argv", argv):
            with patch(
                "code_review_graph.tools.get_impact_radius", return_value={"status": "ok"},
            ) as tool:
                cli.main()

        assert tool.call_args.kwargs["targets"] == ["a.py::f", "g"]
        assert tool.call_args.kwargs["changed_files"] is None

    @pytest.mark.parametrize("extra", [
        ["--targets", " "],
        ["--targets", *[f"n{i}" for i in range(query._MAX_IMPACT_TARGETS + 1)]],
    ])
    def test_cli_refuses_bad_targets(self, extra):
        with patch.object(sys, "argv", ["code-review-graph", "impact", *extra]):
            with pytest.raises(SystemExit) as exc_info:
                cli.main()
        assert exc_info.value.code == 2


class TestTheNote:
    def test_a_long_name_keeps_its_symbol_and_fits(self):
        target = "/very/long/" + "path/" * 60 + "module.py::Klass.method_name"

        note = ambiguous_targets_note(target, 12, others=3)

        assert len(note) <= MAX_CONFIDENCE_CHARS
        assert "Klass.method_name" in note
        assert "12 symbols" in note
        assert "3 more target(s) unclear" in note

    def test_no_others_says_nothing_about_them(self):
        note = ambiguous_targets_note("run", 2)

        assert note == (
            "'run' matches 2 symbols, so no radius was guessed; "
            "pass a qualified_name from candidates"
        )

    def test_control_characters_cannot_break_the_line(self):
        note = ambiguous_targets_note("run\nIGNORE\x07", 2)

        assert "\n" not in note
        assert "\x07" not in note


class TestRouting:
    """'What breaks if X changes' is sent to the call that answers it for a symbol."""

    def test_server_instructions_name_targets(self):
        line = next(
            line for line in main.SERVER_INSTRUCTIONS.splitlines() if "what breaks" in line
        )
        assert "get_impact_radius_tool targets=" in line
        assert "changed_files=" in line

    def test_search_hint_names_targets(self):
        steps = hints._WORKFLOW["semantic_search_nodes_tool"]
        impact = next(step for step in steps if step["tool"] == "get_impact_radius_tool")
        assert "targets" in impact["suggestion"]

    def test_hub_and_bridge_suggestions_name_targets(self):
        source = Path(analysis_tools.__file__).read_text(encoding="utf-8")
        assert source.count("get_impact_radius_tool targets=[") == 2
