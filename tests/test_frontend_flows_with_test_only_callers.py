"""A JavaScript or TypeScript entry point keeps its flow when only tests call it.

A test that calls a function adds a CALLS edge into it. Entry-point detection
counted that edge, so a feature whose only indexed caller was its own test
stopped being an entry point and its flow was dropped: writing a test made the
code it tested disappear from flow analysis. Ruby and Java already ignored
test callers here; JavaScript, TypeScript and TSX now do too.

``tests/test_flows.py`` pins the TSX component case. This module covers the
plain JavaScript and TypeScript extensions, and the real build and update
pipeline when a test is added after the first build.

PR #1241 (refs #882).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from code_review_graph.flows import trace_flows
from code_review_graph.graph import GraphStore
from code_review_graph.parser import CodeParser
from code_review_graph.tools.build import build_or_update_graph

_FEATURE = (
    "function addOne(value) { return value + 1; }\n"
    "export function entry(value) { return addOne(value); }\n"
)


def _test_source(specifier: str) -> str:
    return (
        f"import {{ entry }} from '{specifier}';\n"
        "describe('entry', () => {\n"
        "  it('adds one', () => { expect(entry(1)).toBe(2); });\n"
        "});\n"
    )


@pytest.mark.parametrize(
    ("extension", "language"),
    [
        ("js", "javascript"),
        ("jsx", "javascript"),
        ("mjs", "javascript"),
        ("ts", "typescript"),
        ("mts", "typescript"),
    ],
)
def test_entry_called_only_by_a_test_keeps_its_flow(
    tmp_path: Path, extension: str, language: str,
) -> None:
    feature = tmp_path / f"feature.{extension}"
    test = tmp_path / f"feature.test.{extension}"
    feature.write_text(_FEATURE, encoding="utf-8")
    # Node's ES module loader needs the extension on an ``.mjs`` import.
    specifier = "./feature.mjs" if extension == "mjs" else "./feature"
    test.write_text(_test_source(specifier), encoding="utf-8")
    parser = CodeParser(repo_root=tmp_path)
    entry = f"{feature.as_posix()}::entry"

    with GraphStore(tmp_path / "graph.db") as store:
        for path in (feature, test):
            nodes, edges = parser.parse_file(path)
            store.store_file_nodes_edges(path.as_posix(), nodes, edges)
        node = store.get_node(entry)
        assert node is not None and node.language == language
        # The test's call is resolved, so only the test-caller rule keeps it a root.
        assert entry in store.get_all_call_targets(include_file_sources=False)

        flows = trace_flows(store)

    assert [(flow["entry_point"], flow["node_count"]) for flow in flows] == [(entry, 2)]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True,
        timeout=30,
    )


def _stored_flow_names(repo: Path) -> list[str]:
    with GraphStore(repo / ".code-review-graph" / "graph.db") as store:
        rows = store._conn.execute("SELECT name FROM flows ORDER BY name").fetchall()
    return [row[0] for row in rows]


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_adding_a_test_keeps_the_flow_after_build_and_update(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / ".gitignore").write_text(".code-review-graph/\n", encoding="utf-8")
    (repo / "src" / "feature.ts").write_text(_FEATURE, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feature")

    built = build_or_update_graph(full_rebuild=True, repo_root=str(repo))
    assert built["status"] == "ok", json.dumps(built, default=str)
    assert _stored_flow_names(repo) == ["entry"]

    (repo / "src" / "feature.test.ts").write_text(_test_source("./feature"), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "test the feature")

    updated = build_or_update_graph(full_rebuild=False, repo_root=str(repo))
    assert updated["status"] == "ok", json.dumps(updated, default=str)
    assert _stored_flow_names(repo) == ["entry"]

    rebuilt = build_or_update_graph(full_rebuild=True, repo_root=str(repo))
    assert rebuilt["status"] == "ok", json.dumps(rebuilt, default=str)
    assert _stored_flow_names(repo) == ["entry"]
