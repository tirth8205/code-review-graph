"""The terse answer form: one ``<path>:<line>  <name>`` row per hit.

``query_graph_tool`` and ``semantic_search_nodes_tool`` take
``detail_level="terse"``, and the ``query`` and ``search`` commands take
``--detail-level terse``. Each hit is one text row: the file's path from the
repository root, the line, two spaces, and the qualified name without its
file part. The path is always the file of the node the row names, so
``<path>::<name>`` from any row selects that node again. A row for a name
with no node, such as a call to ``len``, shows where it is used and ends in
``(unresolved)``, so it cannot be read as a node in that file.

With ``--detail-level terse`` the ``query`` and ``search`` commands also exit
3 when the target means more than one symbol and 4 when nothing matched, so a
script can tell those from hits without reading the output. The other levels
keep their old exit codes.

This pins the row format, that rows of every pattern can be sent back, that
paths are from the root (also for Windows spellings), that names are made
safe and stay on one line, the exit codes, and that the ``minimal`` and
``standard`` answers did not change.

Added in PR #1350.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph import cli
from code_review_graph import main as crg_main
from code_review_graph.graph import GraphStore
from code_review_graph.hints import SessionState, generate_hints
from code_review_graph.incremental import full_build, get_db_path
from code_review_graph.parser import EdgeInfo, NodeInfo
from code_review_graph.tools import query as query_module
from code_review_graph.tools import query_graph, semantic_search_nodes

#: A terse row: a path, a colon, a line number, two spaces, a name.
ROW = re.compile(r"^(?P<path>[^\n]+?):(?P<line>\d+)  (?P<name>[^\n]+)$")

CORE = (
    '"""Core."""\n'
    "\n"
    "\n"
    "def helper(value):\n"  # 4
    "    return value * 2\n"
    "\n"
    "\n"
    "def entry(value):\n"  # 8
    "    return helper(value) + 1\n"  # 9
    "\n"
    "\n"
    "class Widget:\n"  # 12
    "    def render(self):\n"  # 13
    "        return entry(3) + helper(4)\n"  # 14
    "\n"
    "\n"
    "def run():\n"  # 17
    "    return 1\n"
)
UTIL = (
    "from pkg.core import helper\n"  # 1
    "\n"
    "\n"
    "def double_all(items):\n"  # 4
    "    return [helper(item) for item in items]\n"  # 5
    "\n"
    "\n"
    "def run():\n"  # 8
    "    return len(items)\n"  # 9
)
TESTS = (
    "from pkg.core import entry\n"
    "\n"
    "\n"
    "def test_entry():\n"  # 4
    "    assert entry(1) == 3\n"  # 5
)


def _write_repo(root: Path) -> None:
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "core.py").write_text(CORE, encoding="utf-8")
    (root / "pkg" / "util.py").write_text(UTIL, encoding="utf-8")
    (root / "tests" / "test_core.py").write_text(TESTS, encoding="utf-8")


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    """A small Python project with its graph built once for the module."""
    root = tmp_path_factory.mktemp("terse-repo")
    _write_repo(root)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    store = GraphStore(get_db_path(root))
    try:
        full_build(root, store)
    finally:
        store.close()
    return root


def _terse(pattern: str, target: str, repo: Path, **kwargs) -> dict:
    return query_graph(pattern, target, str(repo), detail_level="terse", **kwargs)


def _sent_back(row: str) -> str:
    """The target a row stands for: ``<path>::<name>``, or a file row's path."""
    match = ROW.match(row)
    assert match, row
    return match["path"] if match["name"] == match["path"] else f"{match['path']}::{match['name']}"


def _assert_rows(rows: list[str]) -> None:
    for row in rows:
        assert isinstance(row, str), row
        assert ROW.match(row), f"not a terse row: {row!r}"
        path = ROW.match(row)["path"]
        assert not path.startswith("/") and "\\" not in path, row


# ---------------------------------------------------------------------------
# The row format
# ---------------------------------------------------------------------------


class TestRowFormat:
    def test_callers_rows_are_the_call_sites(self, repo):
        result = _terse("callers_of", "helper", repo)

        assert result["status"] == "ok"
        assert result["target"] == "pkg/core.py::helper"
        assert result["results"] == [
            "pkg/core.py:9  entry",
            "pkg/core.py:14  Widget.render",
            "pkg/util.py:5  double_all",
        ]
        assert result["result_count"] == 3
        assert result["results_omitted"] == 0
        # The terse form carries no records, so none of their keys.
        assert not {"edges", "description", "resolution_split"} & set(result)

    def test_callee_with_no_node_shows_its_name_at_the_call(self, repo):
        result = _terse("callees_of", "pkg/util.py::run", repo)

        assert result["results"] == ["pkg/util.py:9  len (unresolved)"]
        # Saying a row is a guess stays the job of the confidence note.
        assert "resolution='direct'" in result["confidence"]

    def test_file_summary_rows_are_definitions(self, repo):
        result = _terse("file_summary", "pkg/core.py", repo)

        assert result["results"] == [
            "pkg/core.py:1  pkg/core.py",
            "pkg/core.py:4  helper",
            "pkg/core.py:8  entry",
            "pkg/core.py:12  Widget",
            "pkg/core.py:13  Widget.render",
            "pkg/core.py:17  run",
        ]

    def test_callee_rows_are_where_the_callee_is_defined(self, repo):
        """The callee lives in another file, so the row is in that file."""
        assert _terse("callees_of", "double_all", repo)["results"] == [
            "pkg/core.py:4  helper",
        ]

    def test_import_rows(self, repo):
        # imports_of names the file imported; importers_of the import line.
        assert _terse("imports_of", "pkg/util.py", repo)["results"] == [
            "pkg/core.py:1  pkg/core.py",
        ]
        assert _terse("importers_of", "pkg/core.py", repo)["results"] == [
            "pkg/util.py:1  pkg/util.py",
            "tests/test_core.py:1  tests/test_core.py",
        ]

    def test_tests_for_and_children_of(self, repo):
        assert _terse("tests_for", "entry", repo)["results"] == [
            "tests/test_core.py:4  test_entry",
        ]
        assert _terse("children_of", "pkg/core.py::Widget", repo)["results"] == [
            "pkg/core.py:13  Widget.render",
        ]

    def test_path_to_rows_are_hops(self, repo):
        result = _terse("path_to", "Widget.render", repo, to="helper")

        assert result["target"] == "pkg/core.py::Widget.render"
        assert result["to"] == "pkg/core.py::helper"
        # The node the hop leaves, at the line where the hop is written.
        assert result["results"] == ["pkg/core.py:14  Widget.render"]
        assert result["weakest_hop"] == "pkg/core.py:14  Widget.render"
        assert result["certainty"] == "direct"
        assert "description" not in result

    def test_path_to_across_files(self, repo):
        result = _terse("path_to", "double_all", repo, to="helper")

        assert result["to"] == "pkg/core.py::helper"
        assert result["results"] == ["pkg/util.py:5  double_all"]

    @pytest.mark.parametrize("pattern, target, extra", [
        ("callers_of", "helper", {}),
        # Both callees live in other nodes; double_all's is in another file.
        ("callees_of", "double_all", {}),
        ("callees_of", "pkg/core.py::Widget.render", {}),
        ("imports_of", "pkg/util.py", {}),
        ("importers_of", "pkg/core.py", {}),
        ("tests_for", "entry", {}),
        ("children_of", "pkg/core.py::Widget", {}),
        ("file_summary", "pkg/core.py", {}),
        ("path_to", "double_all", {"to": "helper"}),
        ("path_to", "pkg/core.py::Widget.render", {"to": "helper"}),
    ])
    def test_every_row_sent_back_selects_its_node(self, pattern, target, extra, repo):
        """``<path>::<name>`` from any row, or a file row's path, resolves."""
        rows = _terse(pattern, target, repo, **extra)["results"]
        assert rows, (pattern, target)
        for row in rows:
            again = _sent_back(row)
            answer = _terse("children_of", again, repo)
            assert answer["status"] == "ok", (row, answer)
            # The node it resolved to is spelled the same way as the row.
            assert answer["target"] == again, row

    def test_ambiguous_target_lists_candidates_as_rows(self, repo):
        result = _terse("callers_of", "run", repo)

        assert result["status"] == "ambiguous"
        assert result["candidates"] == ["pkg/core.py:17  run", "pkg/util.py:8  run"]
        assert result["candidate_count"] == 2
        assert result["candidates_truncated"] is False
        assert "<path>::<name>" in result["summary"]
        chosen = ROW.match(result["candidates"][1])
        again = _terse("callees_of", f"{chosen['path']}::{chosen['name']}", repo)
        assert again["status"] == "ok"
        assert again["target"] == "pkg/util.py::run"

    def test_ambiguous_route_end_lists_candidates_as_rows(self, repo):
        result = _terse("path_to", "run", repo, to="helper")

        assert result["status"] == "ambiguous"
        assert result["endpoint"] == "target"
        assert result["candidates"] == ["pkg/core.py:17  run", "pkg/util.py:8  run"]

    def test_not_found_is_the_same_short_answer(self, repo):
        result = _terse("callers_of", "no_such_symbol", repo)

        assert result["status"] == "not_found"
        assert "confidence" in result

    def test_cap_counts_what_it_cut(self, repo):
        result = _terse("callers_of", "helper", repo, max_results=1)

        assert result["results"] == ["pkg/core.py:9  entry"]
        assert result["result_count"] == 3
        assert result["results_omitted"] == 2
        assert "showing 1, 2 omitted" in result["summary"]

    def test_builtin_skip_has_the_terse_shape(self, repo):
        result = _terse("callers_of", "map", repo)

        assert result["results"] == []
        assert result["skipped"] is True
        assert "edges" not in result and "description" not in result

    def test_search_rows(self, repo):
        result = semantic_search_nodes("double_all", repo_root=str(repo), detail_level="terse")

        assert result["status"] == "ok"
        assert result["results"][0] == "pkg/util.py:4  double_all"
        _assert_rows(result["results"])
        assert result["result_count"] >= 1
        assert result["search_mode"] == "keyword"
        assert not {"total", "truncated", "_hints"} & set(result)

    def test_search_ignores_include_source(self, repo):
        result = semantic_search_nodes(
            "helper", repo_root=str(repo), detail_level="terse",
            include_source=True, expand_neighbors=True,
        )
        _assert_rows(result["results"])

    def test_mcp_tools_pass_the_level_through(self, repo):
        query_answer = asyncio.run(crg_main.query_graph_tool(
            pattern="callers_of", target="helper", repo_root=str(repo), detail_level="terse",
        ))
        search_answer = asyncio.run(crg_main.semantic_search_nodes_tool(
            query="helper", repo_root=str(repo), detail_level="terse",
        ))
        assert query_answer["results"][0] == "pkg/core.py:9  entry"
        _assert_rows(search_answer["results"])


class TestOtherLevelsUnchanged:
    """``terse`` is its own value: callers of the old levels see no change."""

    def test_minimal_rows_are_still_dicts(self, repo):
        result = query_graph("callers_of", "helper", str(repo), detail_level="minimal")

        assert result["description"]
        assert all(isinstance(row, dict) for row in result["results"])
        assert {row["name"] for row in result["results"]} == {
            "entry", "render", "double_all",
        }
        assert all(Path(row["file_path"]).is_absolute() for row in result["results"])

    def test_standard_rows_are_still_records(self, repo):
        result = query_graph("callers_of", "helper", str(repo))

        assert len(result["edges"]) == 3
        assert all("qualified_name" in row for row in result["results"])

    def test_search_minimal_is_unchanged(self, repo):
        result = semantic_search_nodes("helper", repo_root=str(repo), detail_level="minimal")

        assert {"total", "truncated", "search_mode"} <= set(result)
        assert all(isinstance(row, dict) for row in result["results"])


# ---------------------------------------------------------------------------
# Paths from the root, on every system
# ---------------------------------------------------------------------------


class TestPaths:
    def test_every_row_is_relative(self, repo):
        for pattern, target in (
            ("callers_of", "helper"), ("file_summary", "pkg/util.py"),
            ("importers_of", "pkg/core.py"), ("tests_for", "entry"),
        ):
            rows = _terse(pattern, target, repo)["results"]
            assert rows, (pattern, target)
            _assert_rows(rows)
            assert not any(str(repo) in row for row in rows)

    def test_an_absolute_target_is_shown_from_the_root(self, repo):
        result = _terse("file_summary", str(repo / "pkg" / "core.py"), repo)

        assert result["target"] == "pkg/core.py"
        assert result["results"][1] == "pkg/core.py:4  helper"

    @pytest.mark.parametrize("stored, root, expected", [
        # Graphs store POSIX paths; the root may be the native spelling.
        ("C:/work/repo/src/app.py", "C:\\work\\repo", "src/app.py"),
        # Windows paths ignore case.
        ("c:/Work/Repo/src/app.py", "C:\\work\\repo", "src/app.py"),
        # A row from before paths were stored with forward slashes.
        ("C:\\work\\repo\\src\\app.py", "C:\\work\\repo", "src/app.py"),
        # A file outside the repository keeps its full path.
        ("D:/deps/lib.py", "C:\\work\\repo", "D:/deps/lib.py"),
        ("/opt/deps/lib.py", "/work/repo", "/opt/deps/lib.py"),
    ])
    def test_windows_and_outside_paths(self, stored, root, expected):
        assert query_module._terse_path(stored, Path(root)) == expected
        row = query_module._terse_row(stored, 3, "run", Path(root))
        assert row == f"{expected}:3  run"

    @pytest.mark.parametrize("qualified, file_path, expected", [
        ("C:/work/repo/src/app.py::Widget.render", "C:/work/repo/src/app.py", "Widget.render"),
        # A callee known only by a qualified name, with no node behind it.
        ("C:/work/repo/src/b.py::helper", None, "helper"),
        ("C:\\work\\repo\\src\\b.py::helper", None, "helper"),
        # A file's own qualified name is its path.
        ("C:/work/repo/src/app.py", "C:/work/repo/src/app.py", "src/app.py"),
        # Not paths: the backslashes and colons belong to the name.
        ("App\\Http\\Kernel::handle", None, "App\\Http\\Kernel::handle"),
        ("std::vector", None, "std::vector"),
        ("event::user.created", None, "event::user.created"),
        ("len", None, "len"),
    ])
    def test_names_lose_only_their_file_part(self, qualified, file_path, expected):
        assert query_module._terse_name(qualified, file_path, Path("C:\\work\\repo")) == expected

    def test_line_zero_means_no_line(self):
        root = Path("/work/repo")
        assert query_module._terse_row("/work/repo/a.py", None, "x", root) == "a.py:0  x"
        assert query_module._terse_row("/work/repo/a.py", 0, "x", root) == "a.py:0  x"
        assert query_module._terse_row("/work/repo/a.py", True, "x", root) == "a.py:0  x"

    def test_cwd_relative_graph_path_is_trimmed_to_the_root(self, tmp_path):
        root = tmp_path / "fixtures" / "repo"
        root.mkdir(parents=True)
        assert query_module._graph_relative_path(
            "fixtures/repo/src/app.py", root,
        ) == "src/app.py"


# ---------------------------------------------------------------------------
# Names made safe, rows kept to one line
# ---------------------------------------------------------------------------


def _hand_built_repo(tmp_path: Path, nodes: list[NodeInfo], edges=()) -> Path:
    root = tmp_path / "hand"
    (root / ".git").mkdir(parents=True)
    with GraphStore(get_db_path(root)) as store:
        for node in nodes:
            store.upsert_node(node, file_hash="fixture")
        for edge in edges:
            store.upsert_edge(edge)
        store.commit()
    return root


class TestSanitisedNames:
    def test_hidden_characters_are_escaped_and_rows_stay_one_line(self, tmp_path):
        root = tmp_path / "hand"
        file_path = str(root / "pkg" / "evil\u202e.py")
        names = [
            "rtl\u202eoverride",
            "zero\u200bwidth",
            "bell\x07char",
            "line\nbreak",
            "tab\there",
        ]
        root = _hand_built_repo(tmp_path, [
            NodeInfo(
                kind="Function", name=name, file_path=file_path,
                line_start=index + 1, line_end=index + 1, language="python",
            )
            for index, name in enumerate(names)
        ])

        result = _terse("file_summary", "pkg/evil\u202e.py", root)
        rows = result["results"]

        assert rows == [
            "pkg/evil\\u{202E}.py:1  rtl\\u{202E}override",
            "pkg/evil\\u{202E}.py:2  zero\\u{200B}width",
            "pkg/evil\\u{202E}.py:3  bellchar",
            "pkg/evil\\u{202E}.py:4  line\\u{000A}break",
            "pkg/evil\\u{202E}.py:5  tab\\u{0009}here",
        ]
        text = json.dumps(result, ensure_ascii=False)
        for raw in ("\u202e", "\u200b", "\x07"):
            assert raw not in text
        assert all("\n" not in row and "\t" not in row for row in rows)

    def test_control_characters_in_a_path_are_escaped_not_dropped(self, tmp_path):
        # Names lose these characters, but a path that lost its \x01 would
        # point at the clean file next to it. A file's name is its path, so
        # its row shows the path in both columns.
        root = tmp_path / "hand"
        paths = [str(root / "pkg" / name) for name in ("auth.py", "auth\x01.py")]
        root = _hand_built_repo(tmp_path, [
            node
            for path in paths
            for node in (
                NodeInfo(
                    kind="File", name=path, file_path=path,
                    line_start=1, line_end=10, language="python",
                ),
                NodeInfo(
                    kind="Function", name="login", file_path=path,
                    line_start=2, line_end=3, language="python",
                ),
            )
        ])
        clean, crafted = "pkg/auth.py:2  login", "pkg/auth\\u{0001}.py:2  login"
        clean_file = "pkg/auth.py:1  pkg/auth.py"
        crafted_file = "pkg/auth\\u{0001}.py:1  pkg/auth\\u{0001}.py"

        ambiguous = _terse("callers_of", "login", root)
        found = semantic_search_nodes("login", repo_root=str(root), detail_level="terse")
        files = semantic_search_nodes("auth", repo_root=str(root), detail_level="terse")
        summary = _terse("file_summary", "pkg/auth\x01.py", root)

        assert sorted(ambiguous["candidates"]) == [clean, crafted]
        assert sorted(found["results"]) == [clean, crafted]
        assert clean_file in files["results"] and crafted_file in files["results"]
        assert "pkg/auth\\u{0001}.py:1  pkg/auth.py" not in files["results"]
        assert summary["results"] == [crafted_file, crafted]

    def test_ambiguous_and_search_rows_are_escaped_too(self, tmp_path):
        root = tmp_path / "hand"
        nodes = [
            NodeInfo(
                kind="Function", name="dup\u202eme", file_path=str(root / f"{part}.py"),
                line_start=1, line_end=2, language="python",
            )
            for part in ("a", "b")
        ]
        root = _hand_built_repo(tmp_path, nodes)

        ambiguous = _terse("callers_of", "dup\u202eme", root)
        found = semantic_search_nodes("dup", repo_root=str(root), detail_level="terse")

        assert ambiguous["status"] == "ambiguous"
        assert ambiguous["candidates"] == ["a.py:1  dup\\u{202E}me", "b.py:1  dup\\u{202E}me"]
        assert found["results"]
        assert all("\u202e" not in row for row in found["results"])
        _assert_rows(found["results"])

    def test_long_checkout_path_does_not_cut_the_name(self, tmp_path):
        """A qualified name past the display cap still shows its whole tail.

        The cap falls at the end of a qualified name, which is the part a
        terse row shows, so the stored name is used.
        """
        root = tmp_path / "hand"
        # Past the 256-character cap once the name is added, yet under the
        # 260 a Windows path may hold, whatever the temp folder is called.
        room = 250 - len(str(root)) - len("/app.py") - 2
        deep = Path("d" * (room // 2)) / ("e" * (room - room // 2))
        file_path = str(root / deep / "app.py")
        assert len(file_path) < 255 < len(f"{file_path}::render_everything")
        root = _hand_built_repo(tmp_path, [
            NodeInfo(
                kind="Function", name="render_everything", file_path=file_path,
                line_start=7, line_end=9, language="python",
            ),
        ])

        expected = f"{deep.as_posix()}/app.py:7  render_everything"
        assert _terse("file_summary", f"{deep.as_posix()}/app.py", root)["results"] == [
            expected,
        ]
        found = semantic_search_nodes(
            "render_everything", repo_root=str(root), detail_level="terse",
        )
        assert found["results"] == [expected]

    def test_long_names_read_each_file_once(self, tmp_path, monkeypatch):
        """Rows with cut or escaped names read their file's nodes once, not once a row.

        A deep folder or long names push every qualified name past the cap,
        and each such row needs the stored name. Reading the whole file again
        for each row made a terse answer from one big file very slow.
        """
        root = tmp_path / "hand"
        deep = Path("d" * 120) / ("e" * 120)
        file_path = str(root / deep / "app.py")
        count = 30
        nodes = [
            NodeInfo(
                kind="Function", name=f"f{index}‌", file_path=file_path,
                line_start=index + 1, line_end=index + 1, language="python",
            )
            for index in range(count)
        ]
        assert len(f"{file_path}::f0") > 256
        root = _hand_built_repo(tmp_path, nodes)
        reads: list[str] = []
        real = GraphStore.get_nodes_by_file

        def counted(store, path):
            reads.append(path)
            return real(store, path)

        monkeypatch.setattr(GraphStore, "get_nodes_by_file", counted)
        prefix = f"{deep.as_posix()}/app.py"

        def reads_for(detail_level: str) -> tuple[dict, int]:
            reads.clear()
            result = query_graph(
                "file_summary", prefix, str(root),
                detail_level=detail_level, max_results=count,
            )
            return result, len(reads)

        # The standard answer reads the file to find it; terse may read it once more.
        _, standard_reads = reads_for("standard")
        result, terse_reads = reads_for("terse")
        assert result["results"] == [
            f"{prefix}:{i + 1}  f{i}\\u{{200C}}" for i in range(count)
        ]
        assert terse_reads <= standard_reads + 1

        reads.clear()
        found = semantic_search_nodes("f", repo_root=str(root), detail_level="terse", limit=count)
        assert len(found["results"]) == count
        assert all(row.startswith(f"{prefix}:") for row in found["results"])
        assert len(reads) <= 1

    def test_a_huge_name_is_capped(self, tmp_path):
        root = tmp_path / "hand"
        root = _hand_built_repo(tmp_path, [
            NodeInfo(
                kind="Function", name="n" * 2000, file_path=str(root / "a.py"),
                line_start=1, line_end=1, language="python",
            ),
        ])

        (row,) = _terse("file_summary", "a.py", root)["results"]
        assert row == "a.py:1  " + "n" * 256

    def test_escapes_count_towards_the_cap(self, tmp_path):
        """A line break is escaped before the cap, so a name stays at 256."""
        root = tmp_path / "hand"
        root = _hand_built_repo(tmp_path, [
            NodeInfo(
                kind="Function", name="n" * 250 + "\n" + "x" * 10,
                file_path=str(root / "a.py"), line_start=1, line_end=1, language="python",
            ),
            NodeInfo(
                kind="Function", name="m" * 240 + "\t" + "y" * 20,
                file_path=str(root / "a.py"), line_start=2, line_end=2, language="python",
            ),
        ])

        rows = _terse("file_summary", "a.py", root)["results"]
        names = [ROW.match(row)["name"] for row in rows]
        # The escape would pass 256, so it is left out whole, not cut in two.
        assert names[0] == "n" * 250
        assert names[1] == "m" * 240 + "\\u{0009}" + "y" * 8
        assert all(len(name) <= 256 for name in names)

    def test_import_target_names_are_escaped(self, tmp_path):
        root = tmp_path / "hand"
        source = str(root / "a.py")
        root = _hand_built_repo(
            tmp_path,
            [NodeInfo(
                kind="File", name=source, file_path=source,
                line_start=1, line_end=3, language="python",
            )],
            [EdgeInfo(
                kind="IMPORTS_FROM", source=source, target="mod\u202ename",
                file_path=source, line=2,
            )],
        )

        assert _terse("imports_of", "a.py", root)["results"] == [
            "a.py:2  mod\\u{202E}name (unresolved)",
        ]


class TestRowsAreInTheNodesOwnFile:
    """A row's path is the file of the node it names, whatever the edge says."""

    @pytest.fixture()
    def linked(self, tmp_path) -> Path:
        root = tmp_path / "hand"
        a, b = str(root / "a.py"), str(root / "b.py")
        return _hand_built_repo(
            tmp_path,
            [
                NodeInfo(kind="File", name=a, file_path=a, line_start=1, line_end=9,
                         language="python"),
                NodeInfo(kind="File", name=b, file_path=b, line_start=1, line_end=4,
                         language="python"),
                NodeInfo(kind="Function", name="use_it", file_path=a, line_start=3,
                         line_end=8, language="python"),
                NodeInfo(kind="Function", name="thing", file_path=b, line_start=2,
                         line_end=3, language="python"),
            ],
            [
                EdgeInfo(kind="REFERENCES", source=f"{a}::use_it", target=f"{b}::thing",
                         file_path=a, line=5),
                # A call a resolver linked from another file: the row stays in
                # the caller's own file, at the line where the caller starts.
                EdgeInfo(kind="CALLS", source=f"{a}::use_it", target=f"{b}::thing",
                         file_path=str(root / "gen" / "glue.py"), line=40),
                EdgeInfo(kind="IMPORTS_FROM", source=a, target=b, file_path=a, line=1),
                EdgeInfo(kind="IMPORTS_FROM", source=a, target="os", file_path=a, line=2),
            ],
        )

    def test_references_row_is_where_the_reference_is_written(self, linked):
        assert _terse("references_to", "b.py::thing", linked)["results"] == [
            "a.py:5  use_it",
        ]

    def test_a_call_written_in_another_file_keeps_the_callers_file(self, linked):
        assert _terse("callers_of", "b.py::thing", linked)["results"] == [
            "a.py:3  use_it",
        ]
        assert _terse("callees_of", "a.py::use_it", linked)["results"] == [
            "b.py:2  thing",
        ]

    def test_an_import_with_no_node_shows_the_import_line(self, linked):
        assert _terse("imports_of", "a.py", linked)["results"] == [
            "b.py:1  b.py",
            "a.py:2  os (unresolved)",
        ]

    @pytest.mark.parametrize("pattern, target", [
        ("references_to", "b.py::thing"),
        ("callers_of", "b.py::thing"),
        ("callees_of", "a.py::use_it"),
        ("importers_of", "b.py"),
    ])
    def test_rows_sent_back_select_their_node(self, pattern, target, linked):
        rows = _terse(pattern, target, linked)["results"]
        assert rows
        for row in rows:
            again = _sent_back(row)
            answer = _terse("children_of", again, linked)
            assert answer["status"] == "ok", (row, answer)
            assert answer["target"] == again, row


class TestRowsWithNoNodeAreMarked:
    """A row for a name the graph holds no node for ends in ``(unresolved)``.

    Such a row shows where the name is used. Without the mark,
    ``<path>::<name>`` from it would select a symbol of the same name in that
    file: a node the call or import was never tied to.
    """

    @pytest.fixture()
    def same_name(self, tmp_path) -> Path:
        """``go`` calls ``obj.run()``, and its own file also defines ``run``."""
        root = tmp_path / "same-name"
        (root / "pkg").mkdir(parents=True)
        (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (root / "pkg" / "core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        (root / "pkg" / "util.py").write_text(
            "import os\n"  # 1
            "\n"
            "\n"
            "def run():\n"  # 4
            "    return 2\n"
            "\n"
            "\n"
            "def go(obj):\n"  # 8
            "    return obj.run()\n",  # 9
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        store = GraphStore(get_db_path(root))
        try:
            full_build(root, store)
        finally:
            store.close()
        return root

    def test_an_unresolved_callee_is_marked(self, same_name):
        assert _terse("callees_of", "pkg/util.py::go", same_name)["results"] == [
            "pkg/util.py:9  run (unresolved)",
        ]

    def test_an_outside_import_is_marked(self, same_name):
        assert _terse("imports_of", "pkg/util.py", same_name)["results"] == [
            "pkg/util.py:1  os (unresolved)",
        ]

    @pytest.mark.parametrize("pattern, target", [
        ("callees_of", "pkg/util.py::go"),
        ("imports_of", "pkg/util.py"),
    ])
    def test_a_marked_row_sent_back_selects_no_node(self, pattern, target, same_name):
        """``pkg/util.py::run`` is a node, but not the one ``obj.run()`` calls."""
        (row,) = _terse(pattern, target, same_name)["results"]
        for query in ("children_of", "callers_of"):
            answer = _terse(query, _sent_back(row), same_name)
            assert answer["status"] == "not_found", (row, answer)

    def test_an_importer_with_no_node_is_marked(self, tmp_path):
        root = tmp_path / "hand"
        a, b = str(root / "a.py"), str(root / "b.py")
        root = _hand_built_repo(
            tmp_path,
            [NodeInfo(kind="File", name=b, file_path=b, line_start=1, line_end=4,
                      language="python")],
            [EdgeInfo(kind="IMPORTS_FROM", source=a, target=b, file_path=a, line=1)],
        )

        assert _terse("importers_of", "b.py", root)["results"] == [
            "a.py:1  a.py (unresolved)",
        ]


class TestRepeatedRowsAreDropped:
    """A callees_of or imports_of row names the node reached, where it starts.

    So a node called twice, or a file imported twice, would give the same row
    twice. The terse answer keeps one, counts rows rather than call sites or
    imports, and the summary says how many repeats it dropped.
    """

    @pytest.fixture()
    def repeats(self, tmp_path) -> Path:
        root = tmp_path / "repeats"
        (root / "pkg").mkdir(parents=True)
        (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (root / "pkg" / "a.py").write_text(
            "def helper(x):\n"  # 1
            "    return x\n"
            "\n"
            "\n"
            "def twice():\n"  # 5
            "    a = helper(1)\n"  # 6
            "    b = helper(2)\n"  # 7
            "    c = len([a])\n"  # 8
            "    d = len([b])\n"  # 9
            "    return a + b + c + d\n",
            encoding="utf-8",
        )
        (root / "pkg" / "b.py").write_text(
            "from pkg.a import helper\n"  # 1
            "from pkg.a import twice\n"  # 2
            "\n"
            "\n"
            "def other():\n"
            "    return helper(3) + twice()\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        store = GraphStore(get_db_path(root))
        try:
            full_build(root, store)
        finally:
            store.close()
        return root

    def test_a_callee_called_twice_is_one_row(self, repeats):
        result = _terse("callees_of", "pkg/a.py::twice", repeats)

        # Rows with no node show the line of each call, so they stay apart.
        assert result["results"] == [
            "pkg/a.py:1  helper",
            "pkg/a.py:8  len (unresolved)",
            "pkg/a.py:9  len (unresolved)",
        ]
        assert result["result_count"] == 3
        assert result["results_omitted"] == 0
        assert result["summary"].startswith("Found 4 call site(s) across 2 node(s)")
        assert "3 row(s) after dropping 1 repeat(s)" in result["summary"]

    def test_a_file_imported_twice_is_one_row(self, repeats):
        result = _terse("imports_of", "pkg/b.py", repeats)

        assert result["results"] == ["pkg/a.py:1  pkg/a.py"]
        assert result["result_count"] == 1
        assert "1 row(s) after dropping 1 repeat(s)" in result["summary"]

    def test_the_cap_counts_rows_not_repeats(self, repeats):
        result = _terse("callees_of", "pkg/a.py::twice", repeats, max_results=2)

        assert result["results"] == ["pkg/a.py:1  helper", "pkg/a.py:8  len (unresolved)"]
        assert result["result_count"] == 3
        assert result["results_omitted"] == 1
        assert "showing 2, 1 omitted" in result["summary"]

    def test_no_repeats_no_note(self, repeats):
        assert "repeat" not in _terse("callees_of", "pkg/b.py::other", repeats)["summary"]

    @pytest.mark.parametrize("level", ["minimal", "standard"])
    def test_other_levels_still_list_every_call_site(self, level, repeats):
        result = query_graph(
            "callees_of", "pkg/a.py::twice", str(repeats), detail_level=level,
        )

        assert result["result_count"] == 4
        assert len(result["results"]) == 4
        assert "repeat" not in result["summary"]


# ---------------------------------------------------------------------------
# The CLI: rows on stdout, notes on stderr, exit codes
# ---------------------------------------------------------------------------


TERSE = ["--detail-level", "terse"]


def _cli(argv: list[str], repo: Path, monkeypatch) -> int:
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    full = ["code-review-graph", *argv, "--repo", str(repo)]
    with patch.object(sys, "argv", full):
        try:
            cli.main()
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1
    return 0


class TestCli:
    def test_terse_prints_only_rows_on_stdout(self, repo, monkeypatch, capsys):
        code = _cli(["query", "callers_of", "helper", "--detail-level", "terse"], repo, monkeypatch)
        out, err = capsys.readouterr()

        assert code == 0
        assert out.splitlines() == [
            "pkg/core.py:9  entry",
            "pkg/core.py:14  Widget.render",
            "pkg/util.py:5  double_all",
        ]
        assert "Found 3 call site(s)" in err

    def test_ambiguous_target_exits_3(self, repo, monkeypatch, capsys):
        code = _cli(["query", "callers_of", "run", *TERSE], repo, monkeypatch)
        out, err = capsys.readouterr()

        assert code == cli.EXIT_AMBIGUOUS == 3
        assert out.splitlines() == ["pkg/core.py:17  run", "pkg/util.py:8  run"]
        assert "matches 2 node(s)" in err

    def test_ambiguous_route_end_exits_3(self, repo, monkeypatch, capsys):
        code = _cli(["query", "path_to", "run", "--to", "helper", *TERSE], repo, monkeypatch)
        assert code == 3
        assert capsys.readouterr().out.splitlines() == [
            "pkg/core.py:17  run", "pkg/util.py:8  run",
        ]

    def test_route_exit_codes(self, repo, monkeypatch, capsys):
        route = ["query", "path_to", "pkg/core.py::Widget.render", "--to"]
        # A route: 0. No route: 4. A node to itself is no hops, still an answer.
        assert _cli([*route, "helper", *TERSE], repo, monkeypatch) == 0
        assert _cli(
            ["query", "path_to", "helper", "--to", "double_all", *TERSE], repo, monkeypatch,
        ) == 4
        assert _cli([*route, "pkg/core.py::Widget.render", *TERSE], repo, monkeypatch) == 0
        capsys.readouterr()

    def test_a_skipped_builtin_does_not_claim_nothing_matched(
        self, repo, monkeypatch, capsys,
    ):
        code = _cli(["query", "callers_of", "map", *TERSE], repo, monkeypatch)
        out, err = capsys.readouterr()

        assert code == 0
        assert out == ""
        assert "common builtin" in err

    def test_a_route_search_that_stopped_early_does_not_claim_no_route(
        self, repo, monkeypatch, capsys,
    ):
        # With no visits allowed, the search stops before it can rule a route out.
        monkeypatch.setattr(query_module, "_MAX_ROUTE_VISITS", 0)
        code = _cli(
            ["query", "path_to", "helper", "--to", "double_all", *TERSE], repo, monkeypatch,
        )
        out, err = capsys.readouterr()

        assert code == 0
        assert out == ""
        assert "a route may still exist" in err

    @pytest.mark.parametrize("argv", [
        ["query", "callers_of", "no_such_symbol"],
        # The target exists; nothing calls it.
        ["query", "callers_of", "test_entry"],
        ["search", "zzzqqq_nothing"],
    ])
    def test_nothing_found_exits_4(self, argv, repo, monkeypatch, capsys):
        code = _cli([*argv, *TERSE], repo, monkeypatch)
        out, err = capsys.readouterr()

        assert code == cli.EXIT_NOT_FOUND == 4
        assert out == ""
        assert err.strip()

    @pytest.mark.parametrize("argv, status", [
        (["query", "callers_of", "run"], "ambiguous"),
        (["query", "path_to", "run", "--to", "helper"], "ambiguous"),
        (["query", "callers_of", "no_such_symbol"], "not_found"),
        (["query", "callers_of", "test_entry"], "ok"),
        (["query", "path_to", "helper", "--to", "double_all"], "ok"),
        (["search", "zzzqqq_nothing"], "ok"),
        (["query", "path_to", "helper"], "error"),
    ])
    @pytest.mark.parametrize("level", [None, "standard", "minimal"])
    def test_json_levels_keep_exit_0(self, argv, status, level, repo, monkeypatch, capsys):
        """Only terse has the new exit codes, so old scripts see no change."""
        extra = ["--detail-level", level] if level else []
        code = _cli([*argv, *extra], repo, monkeypatch)
        out, err = capsys.readouterr()

        assert code == 0
        assert json.loads(out)["status"] == status
        assert "Error:" not in err

    @pytest.mark.parametrize("argv", [
        ["query", "callers_of", "helper"],
        ["query", "file_summary", "pkg/core.py", "--detail-level", "minimal"],
        ["search", "helper"],
        ["search", "helper", "--detail-level", "terse"],
    ])
    def test_hits_exit_0(self, argv, repo, monkeypatch, capsys):
        assert _cli(argv, repo, monkeypatch) == 0
        assert capsys.readouterr().out.strip()

    def test_an_error_answer_exits_1(self, repo, monkeypatch, capsys):
        code = _cli(["query", "path_to", "helper", *TERSE], repo, monkeypatch)
        out, err = capsys.readouterr()

        assert code == 1
        assert out == ""
        assert err.startswith("Error: path_to needs to")

    def test_existing_error_codes_are_kept(self, tmp_path, monkeypatch, capsys):
        # No graph: 1, as before.
        bare = tmp_path / "bare"
        (bare / ".git").mkdir(parents=True)
        assert _cli(["query", "callers_of", "x"], bare, monkeypatch) == 1
        # A level the command does not know: a usage error, 2.
        assert _cli(["search", "x", "--detail-level", "compact"], bare, monkeypatch) == 2
        capsys.readouterr()

    def test_search_never_exits_3(self, repo, monkeypatch, capsys):
        # ``run`` is two symbols, but a search lists matches, so it is a hit.
        assert _cli(["search", "run", "--detail-level", "terse"], repo, monkeypatch) == 0
        rows = capsys.readouterr().out.splitlines()
        assert "pkg/core.py:17  run" in rows and "pkg/util.py:8  run" in rows

    def test_installed_command_exit_codes(self, repo):
        """The exit code reaches the shell through the real entry point."""
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        env.pop("CRG_DATA_DIR", None)
        base = [sys.executable, "-m", "code_review_graph", "query", "callers_of"]
        codes = {
            target: subprocess.run(
                [*base, target, "--detail-level", "terse", "--repo", str(repo)],
                capture_output=True, text=True, env=env, timeout=120,
            )
            for target in ("helper", "run", "no_such_symbol")
        }
        assert codes["helper"].returncode == 0, codes["helper"].stderr
        assert codes["helper"].stdout.splitlines()[0] == "pkg/core.py:9  entry"
        assert codes["run"].returncode == 3, codes["run"].stderr
        assert codes["no_such_symbol"].returncode == 4, codes["no_such_symbol"].stderr


# ---------------------------------------------------------------------------
# Hints point at the terse form
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["semantic_search_nodes_tool", "refactor_tool"])
def test_hints_suggest_terse_rows_for_locations(tool):
    hints = generate_hints(tool, {}, SessionState())
    step = next(s for s in hints["next_steps"] if s["tool"] == "query_graph_tool")
    assert "detail_level='terse'" in step["suggestion"]
