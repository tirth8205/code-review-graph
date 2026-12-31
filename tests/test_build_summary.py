"""``build`` and ``update`` end with a short summary.

It names the source-like files no parser reads, the slow or large files with
the exact ``.code-review-graphignore`` line that skips each, and says when a
repository is too small for the graph to add much. These tests pin what it
says, that each ignore line really skips its file, that the CLI and the MCP
tool show it, and that collecting it reads no file twice.

Added in PR #1344.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from code_review_graph import build_summary as bs
from code_review_graph import cli
from code_review_graph import incremental as incremental_module
from code_review_graph import main as crg_main
from code_review_graph.graph import GraphStore, _sanitize_name
from code_review_graph.incremental import (
    _load_ignore_patterns,
    _parse_single_file,
    _should_ignore,
    full_build,
    incremental_update,
)


def _write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _py(name: str) -> str:
    return f"def {name}():\n    return 1\n"


def _modules(root: Path, count: int, prefix: str = "m") -> list[str]:
    names = [f"{prefix}{index:02d}.py" for index in range(count)]
    for index, name in enumerate(names):
        _write(root, name, _py(f"{prefix}_fn_{index}"))
    return names


def _build(root: Path) -> dict:
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        return full_build(root, store)


def _graph_files(root: Path) -> set[str]:
    with GraphStore(root / ".code-review-graph" / "graph.db") as store:
        return {Path(path).name for path in store.get_all_files()}


@pytest.fixture(autouse=True)
def _serial(monkeypatch):
    # Serial parsing unless a test asks for a pool: quick and deterministic.
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    incremental_module.clear_nested_ignore_cache()


# ---------------------------------------------------------------------------
# The ignore line
# ---------------------------------------------------------------------------

#: (path, a path the line must not match). The decoys are what the line would
#: also skip, or the file it would miss, if it were written unescaped.
_AWKWARD_PATHS = [
    ("src/plain.py", "src/plain_py"),
    ("we[ir]d *name?.py", "weid Xname1.py"),
    ("#hash.py", "hash.py"),
    ("!bang.py", "bang.py"),
    (" lead.py", "lead.py"),
    ("trail.py ", "trail.py"),
    ("dir with space/x.py", "dir with space/y.py"),
    ("uni/ñandú.py", "uni/nandu.py"),
    ("a‮b.py", "ab.py"),
    ("new\nline.py", "newline.py"),
    ("tab\tin.py", "tabin.py"),
    ("deep/" + "d" * 140 + "/" + "e" * 140 + "/leaf.py", "deep/other.py"),
]


@pytest.mark.parametrize(("path", "decoy"), _AWKWARD_PATHS)
def test_the_ignore_line_skips_exactly_that_file(tmp_path, path, decoy):
    line = bs.ignore_line(path)
    (tmp_path / bs.IGNORE_FILE_NAME).write_text(line + "\n", encoding="utf-8")
    patterns = _load_ignore_patterns(tmp_path)

    assert _should_ignore(path, patterns), (path, line)
    assert not _should_ignore(decoy, patterns), (decoy, line)
    # Fits where names are capped, and _sanitize_name leaves it as it is.
    assert len(line) <= bs.MAX_LINE_CHARS
    assert _sanitize_name(line) == line
    assert "\n" not in line and line == line.strip()


def test_a_plain_path_is_its_own_line_and_windows_separators_become_slashes():
    assert bs.ignore_line("src/app/main.py") == "src/app/main.py"
    assert bs.ignore_line("src\\app\\main.py") == "src/app/main.py"


def test_a_long_line_keeps_both_ends_and_never_cuts_an_escape():
    path = "a/" + "[x]" * 200 + "/end.py"
    line = bs.ignore_line(path)

    assert len(line) <= bs.MAX_LINE_CHARS
    assert line.startswith("a/[[]x]") and line.endswith("/end.py")
    assert line.count("*") == 1
    # The one wildcard sits between whole escapes, never inside one.
    head, tail = line.split("*")
    assert head.endswith(("[[]", "x", "]")) and tail.startswith(("[[]", "x", "]"))
    assert _should_ignore(path, [line])


def test_a_slow_file_named_by_the_build_is_skipped_by_its_line(tmp_path, monkeypatch):
    """End to end: copy the named lines into the ignore file, build again."""
    monkeypatch.setattr(bs, "SLOW_FILE_SECONDS", 0.0)
    _modules(tmp_path, 3)
    _write(tmp_path, "gen/[schema].py", _py("schema"))
    _write(tmp_path, "#hash.py", _py("hashed"))

    first = _build(tmp_path)
    named = {Path(entry.get("file", entry["ignore_line"])).name: entry["ignore_line"]
             for entry in first["build_summary"]["slow_files"]}
    assert named["[schema].py"] == "gen/[[]schema].py"
    assert named["#hash.py"] == "/#hash.py"

    (tmp_path / bs.IGNORE_FILE_NAME).write_text(
        f"{named['[schema].py']}\n{named['#hash.py']}\n", encoding="utf-8",
    )
    incremental_module.clear_nested_ignore_cache()
    _build(tmp_path)

    held = _graph_files(tmp_path)
    assert "[schema].py" not in held and "#hash.py" not in held
    assert {"m00.py", "m01.py", "m02.py"} <= held


# ---------------------------------------------------------------------------
# What the build collects
# ---------------------------------------------------------------------------


def test_a_quick_small_build_names_no_slow_file(tmp_path):
    _modules(tmp_path, 3)

    summary = _build(tmp_path).get("build_summary", {})

    assert "slow_files" not in summary
    assert "hint" not in summary


def test_the_profile_keeps_the_top_files_and_nothing_else():
    rng = random.Random(7)
    profile = bs.ParseProfile()
    records = [(f"f{index}.py", rng.random() * 3, rng.randrange(10_000)) for index in range(5000)]
    for record in records:
        profile.record(*record)

    # Bounded memory whatever the build's size: two heaps of five.
    assert len(profile._slowest) == len(profile._largest) == bs.MAX_LISTED_FILES
    expected = sorted(
        (r for r in records if r[1] >= bs.SLOW_FILE_SECONDS),
        key=lambda r: (-r[1], -r[2], r[0]),
    )[: bs.MAX_LISTED_FILES]
    assert profile.notable() == expected


def test_a_large_file_is_named_even_when_it_parsed_quickly():
    profile = bs.ParseProfile()
    profile.record("small.py", 0.01, 100)
    profile.record("bundle.js", 0.01, bs.LARGE_FILE_BYTES)
    profile.record("slow.py", bs.SLOW_FILE_SECONDS, 100)

    assert [path for path, _s, _b in profile.notable()] == ["slow.py", "bundle.js"]


def test_a_large_quick_file_is_not_called_slow():
    profile = bs.ParseProfile()
    profile.record("bundle.js", 0.01, bs.LARGE_FILE_BYTES)

    summary = bs.summarize(scope="repo", with_parser=1, no_parser={}, profile=profile, small=None)

    assert bs.render_lines(summary)[0] == (
        f"Slow or large files. To skip one, add its line to {bs.IGNORE_FILE_NAME}:"
    )
    assert bs.render_text(summary).startswith("Slow or large files; to skip one")


def test_a_serial_build_times_only_the_parse_as_a_pool_worker_does(tmp_path, monkeypatch):
    """A pool worker stops its clock before edges are relinked; serial must too."""
    _modules(tmp_path, 2)
    clock = [0.0]
    monkeypatch.setattr(incremental_module, "parse_clock", lambda: clock[0])
    real_relink = incremental_module._relink_edges

    def slow_relink(*args):  # noqa: ANN002
        clock[0] += 5.0
        return real_relink(*args)

    monkeypatch.setattr(incremental_module, "_relink_edges", slow_relink)

    summary = _build(tmp_path).get("build_summary", {})

    assert clock[0] == 10.0  # relinking ran for both files
    assert "slow_files" not in summary


def test_a_test_double_without_timings_is_ignored():
    profile = bs.ParseProfile()
    profile.record_result(("a.py", [], [], None, "hash"))
    assert profile.notable() == []


def test_a_worker_result_still_unpacks_as_five_and_carries_its_timing(tmp_path, monkeypatch):
    _write(tmp_path, "mod.py", _py("work"))
    _parse_single_file(("mod.py", str(tmp_path)))  # makes this worker's parser
    ticks = iter([10.0, 12.5])
    monkeypatch.setattr(incremental_module, "parse_clock", lambda: next(ticks))

    result = _parse_single_file(("mod.py", str(tmp_path)))
    rel_path, nodes, edges, error, fhash = result

    assert (rel_path, error) == ("mod.py", None) and nodes and fhash
    assert result == (rel_path, nodes, edges, error, fhash)
    assert result.size == len(b"def work():\n    return 1\n")
    assert result.seconds == 2.5


def test_a_process_pool_build_brings_the_timings_back(tmp_path, monkeypatch):
    """Results cross a process boundary; the timing has to cross with them."""
    monkeypatch.setattr(bs, "SLOW_FILE_SECONDS", 0.0)
    monkeypatch.delenv("CRG_SERIAL_PARSE")
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "process")
    monkeypatch.setattr(incremental_module, "_MAX_PARSE_WORKERS", 2)
    names = _modules(tmp_path, 10)

    slow = _build(tmp_path)["build_summary"]["slow_files"]

    assert len(slow) == bs.MAX_LISTED_FILES
    assert {entry["ignore_line"] for entry in slow} <= set(names)
    assert all(entry["bytes"] > 0 for entry in slow)


def test_a_workers_first_file_is_not_blamed_for_making_the_parser(tmp_path, monkeypatch):
    """The first file a worker parses used to carry the parser's start-up."""
    _write(tmp_path, "first.py", _py("first"))
    real_cls = incremental_module._get_code_parser_cls()

    def slow_to_start(root):  # noqa: ANN001
        deadline = bs.parse_clock() + 0.3
        while bs.parse_clock() < deadline:  # CPU work, as an import would be
            pass
        return real_cls(root)

    monkeypatch.setattr(incremental_module, "_get_code_parser_cls", lambda: slow_to_start)
    incremental_module._PARSE_WORKER_STATE.__dict__.clear()
    try:
        result = _parse_single_file(("first.py", str(tmp_path)))
    finally:
        incremental_module._PARSE_WORKER_STATE.__dict__.clear()

    assert result[3] is None
    assert result.seconds < 0.25


def test_the_parse_clock_is_cpu_time_and_falls_back_to_wall_time(monkeypatch):
    assert bs.parse_clock is getattr(bs.time, "thread_time", bs.time.perf_counter)

    def broken() -> float:
        raise OSError("no thread clock here")

    monkeypatch.setattr(bs.time, "thread_time", broken)
    assert bs._pick_parse_clock() is bs.time.perf_counter


def test_a_failed_parse_still_reports_its_time(tmp_path, monkeypatch):
    _parse_single_file(("missing.py", str(tmp_path)))  # makes this worker's parser
    ticks = iter([10.0, 12.5])
    monkeypatch.setattr(incremental_module, "parse_clock", lambda: next(ticks))

    result = _parse_single_file(("missing.py", str(tmp_path)))

    assert result[3]  # the error
    assert (result.size, result.seconds) == (0, 2.5)


@pytest.mark.parametrize("operation", ["full", "update"])
def test_a_parallel_parse_reports_slow_files_too(tmp_path, monkeypatch, operation):
    monkeypatch.setattr(bs, "SLOW_FILE_SECONDS", 0.0)
    monkeypatch.delenv("CRG_SERIAL_PARSE")
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
    monkeypatch.setattr(incremental_module, "_MAX_PARSE_WORKERS", 2)
    names = _modules(tmp_path, 12)

    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        result = full_build(tmp_path, store)
        if operation == "update":
            for name in names:
                with (tmp_path / name).open("a", encoding="utf-8") as handle:
                    handle.write("\n\ndef more():\n    return 2\n")
            result = incremental_update(tmp_path, store, changed_files=names)

    slow = result["build_summary"]["slow_files"]
    assert len(slow) == bs.MAX_LISTED_FILES
    assert {entry["ignore_line"] for entry in slow} <= set(names)


def test_no_parser_counts_source_like_files_only(tmp_path):
    _modules(tmp_path, 3)
    _write(tmp_path, "build.gradle", "apply plugin: 'java'\n")
    _write(tmp_path, "Lib.groovy", "class Lib {}\n")
    _write(tmp_path, "src/Main.hs", "main = pure ()\n")
    _write(tmp_path, "stubs/a.pyi", "def a() -> int: ...\n")
    _write(tmp_path, "stubs/b.pyi", "def b() -> int: ...\n")
    _write(tmp_path, "stubs/c.PYI", "def c() -> int: ...\n")
    # Not source code: never counted.
    _write(tmp_path, "README.md", "# Title\n")
    _write(tmp_path, "notes.txt", "notes\n")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
    # Ignored by the user: not counted either.
    _write(tmp_path, "skipped/Old.groovy", "class Old {}\n")
    (tmp_path / bs.IGNORE_FILE_NAME).write_text("skipped/\n", encoding="utf-8")

    section = _build(tmp_path)["build_summary"]["no_parser"]

    assert section == {
        "scope": "repo",
        "files": 6,
        "of": 9,
        "share": round(6 / 9, 3),
        "by_extension": {".pyi": 3, ".gradle": 1, ".groovy": 1},
        "other": 1,
    }
    assert bs.render_lines({"no_parser": section}) == [
        "No parser for 6 of 9 source files (67%), so the graph leaves them out: "
        ".pyi 3, .gradle 1, .groovy 1, other 1."
    ]


def test_counting_files_with_no_parser_opens_none_of_them(tmp_path, monkeypatch):
    """The count comes from the check the inventory makes anyway."""
    _modules(tmp_path, 2)
    _write(tmp_path, "Lib.groovy", "class Lib {}\n")
    opened: list[str] = []
    real_is_binary = incremental_module._is_binary

    def spy(path):  # noqa: ANN001
        opened.append(Path(path).name)
        return real_is_binary(path)

    monkeypatch.setattr(incremental_module, "_is_binary", spy)
    no_parser: Counter = Counter()
    incremental_module._collect_files(tmp_path, no_parser=no_parser)

    assert no_parser == Counter({".groovy": 1})
    assert "Lib.groovy" not in opened


def test_a_custom_language_gives_a_file_a_parser(tmp_path):
    _modules(tmp_path, 2)
    _write(tmp_path, "Lib.groovy", "class Lib {}\n")
    _write(
        tmp_path,
        ".code-review-graph/languages.toml",
        '[languages.groovyish]\nextensions = [".groovy"]\ngrammar = "java"\n'
        'class_node_types = ["class_declaration"]\n',
    )

    summary = _build(tmp_path).get("build_summary", {})

    assert "no_parser" not in summary


def test_a_build_with_nothing_to_say_has_no_summary(tmp_path):
    _modules(tmp_path, 12)

    result = _build(tmp_path)

    assert "build_summary" not in result


# ---------------------------------------------------------------------------
# The small-repository note
# ---------------------------------------------------------------------------


def test_a_small_repo_gets_one_note(tmp_path):
    _modules(tmp_path, 3)

    summary = _build(tmp_path)["build_summary"]

    assert summary["small_repo"]["files"] == 3
    assert bs.render_lines(summary) == [
        "Small repository (3 files): the graph adds little over reading the files."
    ]


def test_a_repo_at_the_file_threshold_gets_no_note(tmp_path):
    _modules(tmp_path, bs.SMALL_REPO_MAX_FILES)
    assert "small_repo" not in _build(tmp_path).get("build_summary", {})


def test_a_few_files_with_many_symbols_get_no_note(tmp_path):
    body = "".join(_py(f"f{index}") for index in range(bs.SMALL_REPO_MAX_NODES))
    _write(tmp_path, "big.py", body)
    assert "small_repo" not in _build(tmp_path).get("build_summary", {})


def test_an_empty_repo_gets_no_small_note(tmp_path):
    _write(tmp_path, "notes.txt", "nothing to parse\n")
    assert "build_summary" not in _build(tmp_path)


def test_a_failed_size_check_logs_a_warning_and_adds_no_note(caplog):
    store = MagicMock()
    store._conn.execute.side_effect = sqlite3.OperationalError("database is locked")

    with caplog.at_level(logging.WARNING, logger="code_review_graph.build_summary"):
        assert bs.small_graph_size(store) is None

    assert "database is locked" in caplog.text


def test_the_size_check_does_not_hide_a_bug():
    store = MagicMock()
    store._conn.execute.side_effect = TypeError("not a database error")

    with pytest.raises(TypeError):
        bs.small_graph_size(store)


def test_the_size_check_reads_a_bounded_number_of_rows(tmp_path):
    _modules(tmp_path, 40)
    _build(tmp_path)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        statements: list[str] = []
        store._conn.set_trace_callback(statements.append)
        try:
            assert bs.small_graph_size(store) is None
        finally:
            store._conn.set_trace_callback(None)
    assert statements and all("LIMIT" in statement for statement in statements)


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def test_update_counts_only_the_changed_files(tmp_path):
    _modules(tmp_path, 12)
    _write(tmp_path, "old.groovy", "class Old {}\n")
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        _write(tmp_path, "New.groovy", "class New {}\n")
        _write(tmp_path, "m00.py", _py("changed"))
        # A doc has a parser but is not a source file, so it is not counted.
        _write(tmp_path, "README.md", "# Title\n")
        result = incremental_update(
            tmp_path, store, changed_files=["New.groovy", "m00.py", "README.md"],
        )

    section = result["build_summary"]["no_parser"]
    assert section["scope"] == "changed"
    assert (section["files"], section["of"]) == (1, 2)
    assert bs.render_lines(result["build_summary"]) == [
        "No parser for 1 of 2 changed source files, so the graph leaves it out: .groovy 1."
    ]


def test_an_update_that_parses_nothing_stays_quiet(tmp_path):
    _modules(tmp_path, 3)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        _write(tmp_path, "notes.txt", "notes\n")
        result = incremental_update(tmp_path, store, changed_files=["notes.txt"])

    assert "build_summary" not in result


def test_an_update_that_parses_a_small_repo_keeps_the_note(tmp_path):
    _modules(tmp_path, 3)
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as store:
        full_build(tmp_path, store)
        _write(tmp_path, "m01.py", _py("edited"))
        result = incremental_update(tmp_path, store, changed_files=["m01.py"])

    assert result["build_summary"]["small_repo"]["files"] == 3


# ---------------------------------------------------------------------------
# The CLI
# ---------------------------------------------------------------------------

_SUMMARY = {
    "no_parser": {
        "scope": "repo", "files": 2, "of": 10, "share": 0.2,
        "by_extension": {".groovy": 2},
    },
    "slow_files": [
        {"ignore_line": "gen/[[]big].py", "seconds": 1.234, "bytes": 2 * 1024 * 1024,
         "file": "gen/[big].py"},
    ],
    "ignore_file": bs.IGNORE_FILE_NAME,
    "hint": "x",
}


class TestCli:
    @pytest.fixture(autouse=True)
    def _repo_root_folder(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "repo-root").mkdir()

    @staticmethod
    def _run(command: str, result: dict, *extra: str) -> None:
        argv = ["code-review-graph", command, "--repo", "repo-root", *extra]
        with patch.object(sys, "argv", argv):
            with patch("code_review_graph.graph.GraphStore") as mock_store:
                mock_store.return_value = MagicMock()
                with patch("code_review_graph.incremental.get_db_path") as mock_db:
                    mock_db.return_value = MagicMock()
                    with patch(
                        "code_review_graph.tools.build.build_or_update_graph",
                        return_value=result,
                    ):
                        cli.main()

    def test_build_prints_the_summary_before_the_next_step(self, capsys):
        self._run("build", {
            "files_parsed": 8, "total_nodes": 30, "total_edges": 12,
            "build_summary": _SUMMARY,
        })

        lines = capsys.readouterr().out.rstrip().splitlines()
        assert lines[0].startswith("Full build: 8 files")
        assert lines[1:4] == [
            "No parser for 2 of 10 source files (20%), so the graph leaves them out: "
            ".groovy 2.",
            f"Slow or large files. To skip one, add its line to {bs.IGNORE_FILE_NAME}:",
            "   1.23 s    2.0 MB  gen/[[]big].py",
        ]
        assert lines[-1].startswith("Next: ")

    def test_quiet_build_prints_no_summary(self, capsys):
        self._run("build", {
            "files_parsed": 8, "total_nodes": 30, "total_edges": 12,
            "build_summary": _SUMMARY,
        }, "-q")

        assert capsys.readouterr().out == ""

    def test_update_prints_the_summary_after_its_count_line(self, capsys):
        self._run("update", {
            "status": "ok", "build_type": "incremental", "files_updated": 1,
            "total_nodes": 2, "total_edges": 1,
            "build_summary": {"small_repo": {"files": 3, "nodes": 9}},
        })

        assert capsys.readouterr().out.splitlines() == [
            "Incremental: 1 files updated, 2 nodes, 1 edges (postprocess=full)",
            "Small repository (3 files): the graph adds little over reading the files.",
        ]

    def test_a_result_without_a_summary_prints_as_before(self, capsys):
        self._run("update", {
            "status": "ok", "build_type": "incremental", "files_updated": 0,
            "total_nodes": 0, "total_edges": 0,
        })

        assert capsys.readouterr().out.splitlines() == [
            "Incremental: 0 files updated, 0 nodes, 0 edges (postprocess=full)",
        ]


def test_the_real_cli_build_prints_the_summary(tmp_path, capsys, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _modules(repo, 2)
    _write(repo, "Build.groovy", "class Build {}\n")
    monkeypatch.setattr(sys, "argv", ["code-review-graph", "build", "--repo", str(repo)])

    cli.main()

    out = capsys.readouterr().out
    assert (
        "No parser for 1 of 3 source files (33%), so the graph leaves it out: .groovy 1."
    ) in out
    assert "Small repository (2 files)" in out
    assert out.rstrip().splitlines()[-1].startswith("Next: ")


# ---------------------------------------------------------------------------
# The MCP tool
# ---------------------------------------------------------------------------


def _tool(**kwargs) -> dict:
    tool = getattr(crg_main.build_or_update_graph_tool, "fn", crg_main.build_or_update_graph_tool)
    return asyncio.run(tool(**kwargs))


def test_the_tool_returns_fields_by_default_and_text_when_minimal(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "SLOW_FILE_SECONDS", 0.0)
    (tmp_path / ".code-review-graph").mkdir()
    _modules(tmp_path, 3)
    _write(tmp_path, "Lib.groovy", "class Lib {}\n")

    standard = _tool(repo_root=str(tmp_path), full_rebuild=True, postprocess="none")
    minimal = _tool(
        repo_root=str(tmp_path), full_rebuild=True, postprocess="none", detail_level="minimal",
    )

    summary = standard["build_summary"]
    assert summary["no_parser"]["by_extension"] == {".groovy": 1}
    assert summary["ignore_file"] == bs.IGNORE_FILE_NAME
    assert all(set(entry) >= {"ignore_line", "seconds", "bytes"} for entry in summary["slow_files"])
    assert summary["small_repo"]["files"] == 3

    assert list(minimal["build_summary"]) == ["text"]
    text = minimal["build_summary"]["text"]
    assert text.startswith("No parser for 1 of 4 source files (25%)")
    assert f"add its line to {bs.IGNORE_FILE_NAME}" in text
    assert text.endswith("the graph adds little over reading the files.")


def test_shaping_leaves_other_results_alone():
    assert bs.shape_build_summary({"status": "ok"}, "minimal") == {"status": "ok"}
    assert bs.shape_build_summary("not a dict", "minimal") == "not a dict"
    standard = {"build_summary": _SUMMARY}
    assert bs.shape_build_summary(standard, "standard") is standard
    assert bs.shape_build_summary({"build_summary": {}}, "minimal") == {}


def test_paths_in_the_tool_answer_are_sanitised(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "SLOW_FILE_SECONDS", 0.0)
    profile = bs.ParseProfile()
    profile.record("ok/‮evil.py", 1.0, 10)

    summary = bs.summarize(
        scope="repo", with_parser=1, no_parser={}, profile=profile, small=None,
    )

    entry = summary["slow_files"][0]
    assert entry["file"] == _sanitize_name("ok/‮evil.py")
    assert "‮" not in entry["file"] and "‮" not in entry["ignore_line"]


@pytest.mark.skipif(os.name == "nt", reason="* and ? cannot be in a Windows file name")
def test_an_awkward_file_on_disk_is_skipped_by_its_line(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "SLOW_FILE_SECONDS", 0.0)
    _modules(tmp_path, 2)
    _write(tmp_path, " odd *name?.py", _py("odd"))

    first = _build(tmp_path)
    lines = [entry["ignore_line"] for entry in first["build_summary"]["slow_files"]]
    odd = next(line for line in lines if "odd" in line)
    (tmp_path / bs.IGNORE_FILE_NAME).write_text(odd + "\n", encoding="utf-8")
    incremental_module.clear_nested_ignore_cache()
    _build(tmp_path)

    assert _graph_files(tmp_path) == {"m00.py", "m01.py"}
