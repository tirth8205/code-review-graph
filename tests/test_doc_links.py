"""Markdown and RST sections are indexed and linked to the code they name.

A doc section links to a symbol only when inline code names exactly one
function, class, type or test. Change reports and rename previews then list
the sections that name what changed, so a stale doc is caught in review.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from code_review_graph import cli
from code_review_graph.doc_links import (
    DOC_CITE_KEY,
    DOC_LINKS_ENV,
    is_history_doc,
    normalize_cite,
    parse_doc_sections,
)
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.refactor import apply_refactor, find_dead_code, rename_preview
from code_review_graph.search import hybrid_search
from code_review_graph.tools.query import get_impact_radius
from code_review_graph.tools.refactor_tools import refactor_func
from code_review_graph.tools.review import detect_changes_func

# ---------------------------------------------------------------------------
# Which names count
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    ("build_index", "build_index"),
    ("build_index()", "build_index"),
    ("build_index(x, y)", "build_index"),
    ("GraphStore", "GraphStore"),
    ("GraphStore.get", "GraphStore.get"),
    ("GraphStore.get()", "GraphStore.get"),
    ("pkg.core.build_index", "pkg.core.build_index"),
    ("Foo::bar", "Foo::bar"),
    ("Foo#bar", "Foo#bar"),
    ("~Foo.bar", "Foo.bar"),
    ("@decorate_me", "decorate_me"),
    ("tokenize()", "tokenize"),
])
def test_names_that_count(raw, expected):
    assert normalize_cite(raw) == expected


@pytest.mark.parametrize("raw", [
    # Common words, with or without a call.
    "get", "set", "run", "init", "get()", "run()", "Run", "_get",
    # A plain lower-case word is prose, not a symbol.
    "render", "twice",
    # All capitals, short names, dunder names.
    "JSON", "ab", "__init__",
    # A name on an instance says nothing about which class.
    "self.save", "this.save",
    # Not one identifier path.
    "pip install foo", "a + b", "my-file.md", "x = 1", "",
])
def test_names_that_do_not_count(raw):
    assert normalize_cite(raw) is None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _sections(text: str, language: str = "markdown"):
    sections, truncated = parse_doc_sections(text.encode("utf-8"), language)
    assert not truncated
    return sections


def test_markdown_headings_become_sections_with_unique_anchors():
    sections = _sections(
        "# Getting `Started`\n\ntext\n\nSetext Title\n------------\n\n"
        "## Usage\n\n## Usage\n"
    )
    assert [(s.anchor, s.heading, s.level, s.line_start) for s in sections] == [
        ("#getting-started", "Getting Started", 1, 1),
        ("#setext-title", "Setext Title", 2, 5),
        ("#usage", "Usage", 2, 8),
        ("#usage-1", "Usage", 2, 10),
    ]


def test_markdown_cites_inline_code_only():
    sections = _sections(
        "# Intro\n\n"
        "Call `build_index()` and <code>GraphStore</code>.\n"
        "Plain build_index and GraphStore are prose.\n"
        "Words like `get` and `render` are not names.\n"
    )
    assert sections[0].cites == [("GraphStore", 3), ("build_index", 3)]


def test_markdown_code_fence_is_skipped_but_inline_code_beside_it_counts():
    sections = _sections(
        "# Intro\n\n"
        "```python\n"
        "result = `fenced_name`\n"
        "fenced_call()\n"
        "```\n\n"
        "~~~\n`tilde_fenced`\n~~~\n\n"
        "> ```\n> `quoted_fence`\n> ```\n\n"
        "After the fence, `inline_name` counts.\n"
    )
    assert [text for text, _ in sections[0].cites] == ["inline_name"]


def test_markdown_front_matter_and_html_comments_are_skipped():
    sections = _sections(
        "---\ntitle: `front_matter_name`\n---\n"
        "# Intro\n\n"
        "<!-- `commented_name`\n`still_commented` -->\n"
        "Visible `visible_name`.\n"
    )
    assert [text for text, _ in sections[0].cites] == ["visible_name"]


def test_rst_headings_levels_and_roles():
    sections = _sections(
        "=====\nTitle\n=====\n\n"
        "See :func:`pkg.core.build_index` and :ref:`not_code_ref`.\n\n"
        "Part\n====\n\n"
        "Uses ``GraphStore`` and `a link <https://example.com>`_.\n\n"
        "Detail\n------\n\n"
        "Example::\n\n    `literal_name`\n\n"
        ".. code-block:: python\n\n    ``code_block_name``\n\n"
        ">>> ``doctest_name``\n\n"
        ".. autofunction:: pkg.core.auto_func\n",
        "rst",
    )
    assert [(s.anchor, s.level) for s in sections] == [
        ("#title", 1), ("#part", 2), ("#detail", 3),
    ]
    assert [text for text, _ in sections[0].cites] == ["pkg.core.build_index"]
    assert [text for text, _ in sections[1].cites] == ["GraphStore"]
    assert [text for text, _ in sections[2].cites] == ["pkg.core.auto_func"]


@pytest.mark.parametrize(("path", "history"), [
    ("CHANGELOG.md", True),
    ("docs/HISTORY.rst", True),
    ("changelog.d/123.feature.md", True),
    ("README.md", False),
    ("docs/usage.md", False),
])
def test_release_notes_are_history(path, history):
    assert is_history_doc(path) is history


def test_parser_indexes_docs_as_sections(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text("# Intro\n\nCall `build_index()`.\n", encoding="utf-8")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# 1.0\n\nAdded `build_index()`.\n", encoding="utf-8")
    parser = CodeParser(tmp_path)
    assert parser.detect_language(readme) == "markdown"
    assert parser.detect_language(tmp_path / "guide.rst") == "rst"

    nodes, edges = parser.parse_file(readme)
    section = next(n for n in nodes if n.kind == "DocSection")
    assert section.name == "#intro"
    assert section.language == "markdown"
    assert section.extra["docstring"] == "Intro"
    assert section.extra["doc_cites"] == [["build_index", 3]]
    assert any(e.kind == "CONTAINS" and e.target.endswith("::#intro") for e in edges)

    nodes, _ = parser.parse_file(changelog)
    entry = next(n for n in nodes if n.kind == "DocSection")
    assert "doc_cites" not in entry.extra


# ---------------------------------------------------------------------------
# Links through a real build
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


def _write(repo: Path, relative: str, text: str) -> None:
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _update(repo: Path) -> dict:
    store = GraphStore(get_db_path(repo))
    try:
        return incremental_update(repo, store, base="HEAD~1")
    finally:
        store.close()


def _links(repo: Path) -> set[tuple[str, str, str]]:
    """Every doc link as ``(doc file, section anchor, target symbol)``."""
    store = GraphStore(get_db_path(repo))
    try:
        rows = store._conn.execute(
            "SELECT source_qualified, target_qualified, extra FROM edges "
            "WHERE kind = 'REFERENCES'"
        ).fetchall()
    finally:
        store.close()
    links = set()
    for source, target, extra in rows:
        if DOC_CITE_KEY not in json.loads(extra or "{}"):
            continue
        doc, _, anchor = source.partition("::")
        links.add((Path(doc).name, anchor, target.split("::", 1)[1]))
    return links


CORE = (
    "def build_index(items):\n"
    "    return list(items)\n\n\n"
    "class GraphStore:\n"
    "    def lookup_entry(self, key):\n"
    "        return key\n"
)
README = (
    "# Project\n\n"
    "Call `build_index()` first, then `GraphStore.lookup_entry`.\n\n"
    "## Helpers\n\n"
    "`double_it()` is ambiguous, `dup.double_it` is not.\n"
    "A plain build_index or GraphStore in prose links nothing.\n\n"
    "```python\n"
    "`fenced_only()`\n"
    "fenced_only()\n"
    "```\n"
)
GUIDE = (
    "Guide\n=====\n\n"
    "See :func:`pkg.core.build_index`.\n\n"
    "Store\n-----\n\n"
    "The ``GraphStore`` class.\n"
)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.delenv(DOC_LINKS_ENV, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "Test")
    _write(repo, "pkg/__init__.py", "")
    _write(repo, "pkg/core.py", CORE)
    _write(
        repo, "pkg/other.py",
        "def double_it():\n    return 2\n\n\ndef fenced_only():\n    return 0\n",
    )
    _write(repo, "pkg/dup.py", "def double_it():\n    return 3\n")
    _write(repo, "README.md", README)
    _write(repo, "docs/guide.rst", GUIDE)
    _write(repo, "CHANGELOG.md", "# 1.0\n\nAdded `build_index()`.\n")
    _commit(repo, "init")
    store = GraphStore(get_db_path(repo))
    try:
        result = full_build(repo, store)
    finally:
        store.close()
    assert result["doc_links"]["links"] == 5
    return repo


def test_build_links_exact_and_qualified_names_only(repo):
    assert _links(repo) == {
        ("README.md", "#project", "build_index"),
        ("README.md", "#project", "GraphStore.lookup_entry"),
        # ``double_it`` names two functions; ``dup.double_it`` names one.
        ("README.md", "#helpers", "double_it"),
        ("guide.rst", "#guide", "build_index"),
        ("guide.rst", "#store", "GraphStore"),
    }
    store = GraphStore(get_db_path(repo))
    try:
        target = store._conn.execute(
            "SELECT e.target_qualified FROM edges e WHERE e.kind = 'REFERENCES' "
            "AND e.source_qualified LIKE '%README.md::#helpers'"
        ).fetchone()[0]
        sections = store._conn.execute(
            "SELECT name, extra FROM nodes WHERE kind = 'DocSection' "
            "AND file_path LIKE '%guide.rst'"
        ).fetchall()
    finally:
        store.close()
    assert target.endswith("dup.py::double_it")
    assert {name: json.loads(extra)["doc_level"] for name, extra in sections} == {
        "#guide": 1, "#store": 2,
    }


def test_ambiguous_plain_fenced_and_release_note_names_link_nothing(repo):
    targets = {(doc, target) for doc, _, target in _links(repo)}
    # ``double_it()`` alone is ambiguous: only ``dup.double_it`` linked.
    assert sum(1 for _, target in targets if target == "double_it") == 1
    # ``fenced_only`` appears only in a code fence.
    assert not any(target == "fenced_only" for _, target in targets)
    # Release notes keep their sections but link nothing.
    assert not any(doc == "CHANGELOG.md" for doc, _ in targets)


def test_doc_links_keep_nothing_alive_and_stay_out_of_impact(repo):
    store = GraphStore(get_db_path(repo))
    try:
        dead = {entry["name"] for entry in find_dead_code(store)}
    finally:
        store.close()
    # Named by docs, called by no code: still dead.
    assert "build_index" in dead

    impact = get_impact_radius(changed_files=["pkg/core.py"], repo_root=str(repo))
    kinds = {node.get("kind") for node in impact.get("impacted_nodes", [])}
    assert "DocSection" not in kinds
    assert not any(
        str(node.get("file_path", "")).endswith((".md", ".rst"))
        for node in impact.get("impacted_nodes", [])
    )


def test_search_ranks_code_above_a_heading_with_the_same_words(repo):
    _write(repo, "docs/indexing.md", "# Build index\n\nHow the index is built.\n")
    _commit(repo, "doc")
    _update(repo)
    store = GraphStore(get_db_path(repo))
    try:
        results = hybrid_search(store, "build index", limit=5)
        docs = hybrid_search(store, "build index", kind="DocSection", limit=5)
    finally:
        store.close()
    assert results[0]["name"] == "build_index"
    assert docs and all(row["kind"] == "DocSection" for row in docs)


def test_doc_sections_stay_out_of_communities(repo):
    store = GraphStore(get_db_path(repo))
    try:
        grouped = store._conn.execute(
            "SELECT count(*) FROM nodes WHERE kind = 'DocSection' "
            "AND community_id IS NOT NULL"
        ).fetchone()[0]
    finally:
        store.close()
    assert grouped == 0


def test_update_drops_a_link_when_its_name_becomes_ambiguous(repo):
    _write(repo, "pkg/extra.py", "def build_index():\n    return []\n")
    _commit(repo, "second build_index")
    result = _update(repo)
    assert result["doc_links"]["removed"] >= 1
    links = _links(repo)
    # The bare name now means two functions; the qualified RST cite still one.
    assert ("README.md", "#project", "build_index") not in links
    assert ("guide.rst", "#guide", "build_index") in links


def test_update_follows_an_edited_doc(repo):
    _write(repo, "README.md", README.replace("`build_index()` first, then ", ""))
    _commit(repo, "doc edit")
    _update(repo)
    links = _links(repo)
    assert ("README.md", "#project", "build_index") not in links
    assert ("README.md", "#project", "GraphStore.lookup_entry") in links


# ---------------------------------------------------------------------------
# Change reports and rename previews
# ---------------------------------------------------------------------------


def _change_build_index(repo: Path) -> None:
    _write(repo, "pkg/core.py", CORE.replace("list(items)", "sorted(items)"))
    _commit(repo, "change build_index")
    _update(repo)


def _doc_files(entries: list[dict]) -> list[tuple[str, int]]:
    return sorted((Path(entry["file"]).name, entry["line"]) for entry in entries)


def test_detect_changes_lists_docs_that_name_the_changed_symbol(repo):
    _change_build_index(repo)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    assert result["status"] == "ok"
    assert result["doc_sections_total"] == 2
    assert _doc_files(result["doc_sections"]) == [("README.md", 3), ("guide.rst", 4)]
    readme = next(e for e in result["doc_sections"] if e["file"].endswith("README.md"))
    assert readme["name"] == "Project"
    assert readme["cites"] == ["build_index"]
    assert "2 doc section(s) name code this change touches" in result["summary"]
    assert "README.md#project" in result["summary"]

    minimal = detect_changes_func(
        base="HEAD~1", repo_root=str(repo), detail_level="minimal",
    )
    assert minimal["doc_section_count"] == 2


def test_cli_detect_changes_lists_the_docs(repo, monkeypatch, capsys):
    _change_build_index(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        sys, "argv", ["code-review-graph", "detect-changes", "--repo", str(repo)],
    )
    cli.main()
    result = json.loads(capsys.readouterr().out)
    assert _doc_files(result["doc_sections"]) == [("README.md", 3), ("guide.rst", 4)]
    assert result["doc_sections_total"] == 2


def test_detect_changes_lists_docs_that_name_a_removed_symbol(repo):
    _write(repo, "pkg/core.py", CORE.split("\n\n\nclass")[0] + "\n")
    _commit(repo, "remove GraphStore")
    _update(repo)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    removed = {
        Path(entry["file"]).name: entry.get("cites_removed")
        for entry in result["doc_sections"]
    }
    assert removed == {
        "README.md": ["GraphStore.lookup_entry"],
        "guide.rst": ["GraphStore"],
    }
    # A doc that names a removed symbol does not use it.
    for entry in result["removed_symbols"]:
        assert not any(".md" in user or ".rst" in user for user in entry.get("used_by", []))


def test_detect_changes_lists_docs_that_name_a_symbol_renamed_by_hand(repo):
    _write(repo, "pkg/core.py", CORE.replace("def build_index(items)", "def make_index(items)"))
    _commit(repo, "rename by hand")
    _update(repo)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    removed = {
        Path(entry["file"]).name: entry.get("cites_removed")
        for entry in result["doc_sections"]
    }
    assert removed == {
        "README.md": ["build_index"],
        "guide.rst": ["pkg.core.build_index"],
    }


def test_detect_changes_lists_docs_that_name_code_in_a_deleted_file(repo):
    (repo / "pkg" / "dup.py").unlink()
    _commit(repo, "delete dup.py")
    _update(repo)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    entries = [(Path(e["file"]).name, e.get("cites_removed")) for e in result["doc_sections"]]
    # ``double_it()`` still means the function in other.py; only the
    # qualified ``dup.double_it`` lost its symbol.
    assert entries == [("README.md", ["dup.double_it"])]


def test_detect_changes_skips_a_doc_the_change_also_edits(repo):
    _write(repo, "pkg/core.py", CORE.replace("list(items)", "sorted(items)"))
    _write(repo, "README.md", README.replace("first", "before anything"))
    _commit(repo, "code and doc")
    _update(repo)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    assert _doc_files(result["doc_sections"]) == [("guide.rst", 4)]


def test_rename_preview_lists_docs_and_apply_leaves_them_alone(repo):
    store = GraphStore(get_db_path(repo))
    try:
        preview = rename_preview(store, "build_index", "make_index")
    finally:
        store.close()
    assert preview is not None
    assert _doc_files(preview["doc_sections"]) == [("README.md", 3), ("guide.rst", 4)]
    assert not any(edit["file"].endswith((".md", ".rst")) for edit in preview["edits"])

    tool = refactor_func(
        mode="rename", old_name="build_index", new_name="make_index", repo_root=str(repo),
    )
    assert tool["doc_sections_total"] == 2
    assert "2 doc section(s) name it" in tool["summary"]
    minimal = refactor_func(
        mode="rename", old_name="build_index", new_name="make_index",
        repo_root=str(repo), detail_level="minimal",
    )
    assert set(minimal["doc_sections"][0]) == {"file", "line"}

    before = (repo / "README.md").read_text(encoding="utf-8")
    applied = apply_refactor(tool["refactor_id"], repo)
    assert applied["status"] == "ok"
    assert "def make_index" in (repo / "pkg" / "core.py").read_text(encoding="utf-8")
    assert (repo / "README.md").read_text(encoding="utf-8") == before


def test_forget_links_docs_again(repo):
    from code_review_graph.forget import forget_files

    store = GraphStore(get_db_path(repo))
    try:
        dup = store._conn.execute(
            "SELECT DISTINCT file_path FROM nodes WHERE file_path LIKE '%dup.py'"
        ).fetchone()[0]
        forget_files(store, repo, [dup])
        targets = {
            row[0] for row in store._conn.execute(
                "SELECT target_qualified FROM edges WHERE kind = 'REFERENCES' "
                "AND source_qualified LIKE '%README.md::#helpers'"
            )
        }
    finally:
        store.close()
    links = _links(repo)
    # README was re-parsed because it named a forgotten symbol; the links it
    # had to code that is still there come back.
    assert ("README.md", "#project", "build_index") in links
    # ``double_it()`` now names one function, so the bare cite links to it,
    # and ``dup.double_it`` names nothing.
    assert len(targets) == 1
    assert next(iter(targets)).endswith("other.py::double_it")


# ---------------------------------------------------------------------------
# The off switch and custom languages
# ---------------------------------------------------------------------------


def test_off_switch_indexes_no_docs(tmp_path, monkeypatch):
    monkeypatch.setenv(DOC_LINKS_ENV, "0")
    parser = CodeParser(tmp_path)
    assert parser.detect_language(tmp_path / "README.md") is None
    assert parser.detect_language(tmp_path / "guide.rst") is None


def test_off_switch_removes_docs_and_links_on_the_next_update(repo, monkeypatch):
    assert _links(repo)
    monkeypatch.setenv(DOC_LINKS_ENV, "off")
    _change_build_index(repo)
    assert _links(repo) == set()
    store = GraphStore(get_db_path(repo))
    try:
        docs = store._conn.execute(
            "SELECT count(*) FROM nodes WHERE language IN ('markdown', 'rst')"
        ).fetchone()[0]
    finally:
        store.close()
    assert docs == 0
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    assert result["doc_sections"] == []
    assert "doc section" not in result["summary"]


def test_a_custom_language_that_claims_markdown_wins(tmp_path, monkeypatch):
    monkeypatch.delenv(DOC_LINKS_ENV, raising=False)
    config = tmp_path / ".code-review-graph" / "languages.toml"
    config.parent.mkdir()
    config.write_text(
        "[languages.markdown]\n"
        'extensions = [".md"]\n'
        'grammar = "markdown"\n'
        'class_node_types = ["section"]\n'
        'name_field = ["inline"]\n',
        encoding="utf-8",
    )
    readme = tmp_path / "README.md"
    readme.write_text("# Intro\n\nCall `build_index()`.\n", encoding="utf-8")
    parser = CodeParser(tmp_path)
    assert parser.detect_language(readme) == "markdown"
    assert parser.detect_language(tmp_path / "guide.rst") == "rst"
    nodes, _ = parser.parse_file(readme)
    assert not any(node.kind == "DocSection" for node in nodes)
