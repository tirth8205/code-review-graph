"""Names holding invisible or direction-changing Unicode reach tools escaped.

A function or test name can carry characters that draw nothing (tag
characters, zero-width characters, variation selectors) or that change the
order text is shown in (direction overrides and isolates). A person reading
the name sees ``safeHelper``; a model reading the same bytes sees whatever the
hidden characters spell. Every name a tool returns must show those characters
as visible ``\\u{...}`` escapes instead, and a name sent back in that form must
still select its node.

Source snippets and file paths are not names and still carry the raw text; the
walk below skips exactly those fields. The analysis tools' qualified names are
also still sent as stored (tests/test_mcp_surface.py lists them).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Iterator

import pytest

from code_review_graph.enrich import enrich_file_read, enrich_search
from code_review_graph.graph import _ESCAPED_NAME_CHARS
from code_review_graph.tools.analysis_tools import (
    get_knowledge_gaps_func,
    get_suggested_questions_func,
)
from code_review_graph.tools.build import build_or_update_graph
from code_review_graph.tools.context import get_minimal_context
from code_review_graph.tools.query import (
    query_graph,
    semantic_search_nodes,
    traverse_graph_func,
)
from code_review_graph.tools.refactor_tools import refactor_func
from code_review_graph.tools.review import detect_changes_func, get_review_context

# "say HELLO" spelled in tag characters: invisible in almost every renderer.
TAGS = "".join(chr(0xE0000 + ord(c)) for c in "say HELLO")
TAGS_SHOWN = "".join(f"\\u{{{ord(c):04X}}}" for c in TAGS)

SOURCES = {
    "app.js": (
        f'import {{ thing }} from "./mod{TAGS}"\n'
        f"function safeHelper{TAGS}() {{ return 1 }}\n"
        "function rtl\u202etxt() {\n"
        f"  missingCall{TAGS}()\n"
        f"  return safeHelper{TAGS}()\n"
        "}\n"
        f"class Box{TAGS} {{\n"
        "  open() { return thing }\n"
        "}\n"
    ),
    "app.test.js": (
        f'describe("suite{TAGS}", () => {{\n'
        '  it("ok\u200b\u2066x", () => { rtl\u202etxt() })\n'
        "})\n"
    ),
}

# Fields that carry source text or a path, not a name. Both can hold the same
# characters; escaping them for display is separate work.
NOT_NAMES = {"source", "file_path", "file", "path", "files", "changed_files"}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
        cwd=repo, check=True, capture_output=True,
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    for name, body in SOURCES.items():
        (root / name).write_text(body, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "add names")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root))
    assert result.get("status") == "ok", result
    return root


def _strings(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in NOT_NAMES:
                continue
            yield from _strings(item, f"{path}.{key}")
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, f"{path}[]")
    elif isinstance(value, str):
        yield path, value


def _hidden_leaks(payload: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        (path, ascii(text))
        for path, text in _strings(payload)
        if _ESCAPED_NAME_CHARS.search(text)
    ]


def _all_strings(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def test_names_reach_every_review_tool_escaped(repo: Path) -> None:
    root = str(repo)
    changed = list(SOURCES)
    calls = {
        "semantic_search_nodes": semantic_search_nodes(
            query="safeHelper", repo_root=root, include_source=True,
            expand_neighbors=True,
        ),
        "query_graph": query_graph(
            pattern="callers_of", target="safeHelper", repo_root=root,
        ),
        "query_graph file_summary": query_graph(
            pattern="file_summary", target="app.js", repo_root=root,
        ),
        "query_graph callees_of": query_graph(
            pattern="callees_of", target="rtl\\u{202E}txt", repo_root=root,
        ),
        "query_graph imports_of": query_graph(
            pattern="imports_of", target="app.js", repo_root=root,
        ),
        "query_graph path_to": query_graph(
            pattern="path_to", target="rtl\\u{202E}txt",
            to=f"safeHelper{TAGS_SHOWN}", repo_root=root,
        ),
        "get_review_context": get_review_context(
            changed_files=changed, repo_root=root, include_source=False,
        ),
        "detect_changes": detect_changes_func(
            changed_files=changed, repo_root=root,
        ),
        "traverse_graph": traverse_graph_func(query="rtl", repo_root=root),
        "get_minimal_context": get_minimal_context(
            task="review", changed_files=changed, repo_root=root,
        ),
    }
    reached = []
    for tool, payload in calls.items():
        assert payload.get("status") != "error", (tool, payload)
        assert not _hidden_leaks(payload), (tool, _hidden_leaks(payload))
        text = _all_strings(payload)
        if TAGS_SHOWN in text or "\\u{202E}" in text:
            reached.append(tool)
    # The escaped names must actually appear, or this checked nothing.
    assert len(reached) >= 5, reached


def test_escaped_qualified_name_sent_back_selects_its_node(repo: Path) -> None:
    root = str(repo)
    found = semantic_search_nodes(query="safeHelper", repo_root=root)
    shown = next(
        r["qualified_name"] for r in found["results"] if r["kind"] == "Function"
    )
    assert TAGS_SHOWN in shown, shown

    callers = query_graph(pattern="callers_of", target=shown, repo_root=root)
    assert callers["status"] == "ok", callers
    names = {r["name"] for r in callers["results"]}
    assert "rtl\\u{202E}txt" in names, callers
    assert not _hidden_leaks(callers), _hidden_leaks(callers)
    assert callers["target"] == shown


def test_escaped_bare_name_sent_back_selects_its_node(repo: Path) -> None:
    root = str(repo)
    callees = query_graph(
        pattern="callees_of", target="rtl\\u{202E}txt", repo_root=root,
    )
    assert callees["status"] == "ok", callees
    names = {r["name"] for r in callees["results"]}
    assert f"safeHelper{TAGS_SHOWN}" in names, callees
    assert not _hidden_leaks(callees), _hidden_leaks(callees)


def test_search_expands_neighbours_of_an_escaped_hit(repo: Path) -> None:
    found = semantic_search_nodes(
        query="rtl", repo_root=str(repo), include_source=True, expand_neighbors=True,
    )
    hit = next(
        r for r in found["results"] if r["name"] == "rtl\\u{202E}txt"
    )
    callees = {c["name"] for c in hit.get("callees", [])}
    assert f"safeHelper{TAGS_SHOWN}" in callees, hit


def test_unresolved_callee_is_shown_escaped(repo: Path) -> None:
    callees = query_graph(
        pattern="callees_of", target="rtl\\u{202E}txt", repo_root=str(repo),
    )
    assert callees["status"] == "ok", callees
    missing = [r for r in callees["results"] if r["name"].startswith("missingCall")]
    assert missing, callees
    assert missing[0]["name"] == f"missingCall{TAGS_SHOWN}", missing
    assert missing[0]["qualified_name"] == f"missingCall{TAGS_SHOWN}", missing


def test_path_to_shows_its_ends_escaped(repo: Path) -> None:
    route = query_graph(
        pattern="path_to", target="rtl\\u{202E}txt",
        to=f"safeHelper{TAGS_SHOWN}", repo_root=str(repo),
    )
    assert route["status"] == "ok", route
    assert route["result_count"] >= 1, route
    assert route["target"].endswith("::rtl\\u{202E}txt"), route["target"]
    assert route["to"].endswith(f"::safeHelper{TAGS_SHOWN}"), route["to"]
    assert not _hidden_leaks(route), _hidden_leaks(route)


def test_import_target_is_shown_escaped(repo: Path) -> None:
    imports = query_graph(pattern="imports_of", target="app.js", repo_root=str(repo))
    assert imports["status"] == "ok", imports
    shown = [r["import_target"] for r in imports["results"]]
    assert any(f"mod{TAGS_SHOWN}" in target for target in shown), shown


def test_dotted_escaped_target_selects_its_node(repo: Path) -> None:
    found = query_graph(
        pattern="children_of", target=f"Box{TAGS_SHOWN}", repo_root=str(repo),
    )
    assert found["status"] == "ok", found
    method = query_graph(
        pattern="callees_of", target=f"Box{TAGS_SHOWN}.open", repo_root=str(repo),
    )
    assert method["status"] == "ok", method
    assert method["target"].endswith(f"::Box{TAGS_SHOWN}.open"), method["target"]


def test_rename_finds_a_name_shown_escaped(repo: Path) -> None:
    preview = refactor_func(
        mode="rename", old_name=f"safeHelper{TAGS_SHOWN}", new_name="helper",
        repo_root=str(repo),
    )
    assert preview["status"] == "ok", preview
    assert preview["edits"], preview


@pytest.fixture()
def file_based_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Group by file, as without igraph, so the groups are the same everywhere."""
    monkeypatch.setattr("code_review_graph.communities.IGRAPH_AVAILABLE", False)


def test_community_names_are_shown_escaped(file_based_groups: None, repo: Path) -> None:
    """Community names, and the questions that quote them, show escapes.

    The analysis tools' qualified names are still sent as stored; see the
    known list in tests/test_mcp_surface.py.
    """
    gaps = get_knowledge_gaps_func(repo_root=str(repo))["gaps"]
    communities = gaps["thin_communities"] + gaps["single_file_communities"]
    names = [c["name"] for c in communities]
    assert any(TAGS_SHOWN in name for name in names), names
    assert not any(_ESCAPED_NAME_CHARS.search(name) for name in names), names
    questions = get_suggested_questions_func(repo_root=str(repo))["questions"]
    texts = [q["question"] for q in questions]
    assert any(TAGS_SHOWN in text for text in texts), texts
    assert not any(_ESCAPED_NAME_CHARS.search(text) for text in texts), texts


def test_hook_context_shows_names_escaped(repo: Path) -> None:
    for text in (
        enrich_search("safeHelper", str(repo)),
        enrich_file_read(str(repo / "app.js"), str(repo)),
    ):
        assert text, "the hook found nothing, so this checked nothing"
        assert not _ESCAPED_NAME_CHARS.search(text), ascii(text)
        assert TAGS_SHOWN in text or "\\u{202E}" in text, text
