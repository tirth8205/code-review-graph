"""Markdown and RST sections are indexed and linked to the code they name.

A doc section links to a symbol only when inline code names exactly one
function, class or type outside test files. Change reports and rename previews
then list the sections that name what changed, so a stale doc is caught in
review. Added in PR #1363.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from code_review_graph import changes as changes_module
from code_review_graph import cli
from code_review_graph.change_details import build_change_details
from code_review_graph.changes import analyze_changes
from code_review_graph.doc_links import (
    DOC_CITE_KEY,
    DOC_CITES_KEY,
    DOC_LINKS_ENV,
    MAX_CITES_PER_SECTION,
    MAX_DOC_BYTES,
    MAX_HEADING_CHARS,
    MAX_LINE_CHARS,
    MAX_SECTION_CHARS,
    cite_parts,
    is_history_doc,
    link_doc_sections,
    normalize_cite,
    parse_doc_sections,
    sections_citing_removed,
)
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path, incremental_update
from code_review_graph.parser import CodeParser, NodeInfo
from code_review_graph.refactor import apply_refactor, find_dead_code, rename_preview
from code_review_graph.search import hybrid_search
from code_review_graph.tools.query import get_impact_radius
from code_review_graph.tools.refactor_tools import refactor_func
from code_review_graph.tools.review import detect_changes_func
from tests.growth import assert_time_grows_with_size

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
    ("tokenize( )", "tokenize"),
])
def test_names_that_count(raw, expected):
    assert normalize_cite(raw) == expected


@pytest.mark.parametrize("raw", [
    # Common words, with or without a call.
    "get", "set", "run", "init", "get()", "run()", "Run", "_get",
    # A plain lower-case word is prose, not a symbol, and with arguments it
    # reads as SQL or pseudo-code as often as a call.
    "render", "twice", "communities(parent_id)", "tokenize(text)",
    # All capitals, short names, dunder names.
    "JSON", "ab", "__init__",
    # A name on an instance says nothing about which class.
    "self.save", "this.save",
    # Not one identifier path.
    "pip install foo", "a + b", "my-file.md", "x = 1", "",
])
def test_names_that_do_not_count(raw):
    assert normalize_cite(raw) is None


@pytest.mark.parametrize(("raw", "expected"), [
    ("pkg/core.py", "pkg/core.py"),
    ("./pkg/core.py", "pkg/core.py"),
    ("core.py", "core.py"),
    ("src/app.ts", "src/app.ts"),
    (".github/workflows/ci.yml", ".github/workflows/ci.yml"),
    # Outside the repository, or not a plain relative path.
    ("../core.py", None),
    ("/etc/core.py", None),
    ("pkg/./core.py", None),
    # Docs are not code; an unknown extension is not a file the graph reads.
    ("docs/USAGE.md", None),
    ("notes/todo.txt", None),
])
def test_file_paths_that_count(raw, expected):
    assert normalize_cite(raw) == expected


def test_a_file_path_splits_on_folders_and_a_symbol_path_on_dots():
    assert cite_parts("pkg/core.py") == ("pkg", "core.py")
    assert cite_parts("core.py") == ("core.py",)
    assert cite_parts("GraphStore.get") == ("GraphStore", "get")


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
        "## Usage\n\n##\tUsage ##  \n"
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
        "See :func:`pkg.core.build_index`, :py:meth:`Store.find_one` and "
        ":ref:`not_code_ref`.\n\n"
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
    assert [text for text, _ in sections[0].cites] == [
        "pkg.core.build_index", "Store.find_one",
    ]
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


# ---------------------------------------------------------------------------
# Size limits: a crafted doc cannot stall a build
# ---------------------------------------------------------------------------

def _read_doc(source: bytes, language: str = "markdown"):
    """The heading and names of each section, and whether the file was cut short."""
    sections, truncated = parse_doc_sections(source, language)
    return [(section.heading, section.cites) for section in sections], truncated


# Lines of at most ``MAX_LINE_CHARS`` that one section reads whole. With more of
# them, or longer ones, both sizes of a shape would be cut to the same length,
# and slow work would seem to grow in line with the size.
_LINES_READ = MAX_SECTION_CHARS // MAX_LINE_CHARS


# ``n`` is the size of a shape in eighths. A huge line is cut before it is read:
# those shapes check the cut, and the lines of the others are never cut.
@pytest.mark.parametrize(("crafted", "headings", "heading"), [
    pytest.param(
        lambda n: "# " + "*a " * (MAX_DOC_BYTES // 24 * n), 1, ("*a " * 67)[:MAX_HEADING_CHARS],
        id="huge emphasis heading",
    ),
    pytest.param(
        lambda n: "# " + "[" * (MAX_DOC_BYTES // 8 * n - 4), 1, "[" * MAX_HEADING_CHARS,
        id="huge link heading",
    ),
    pytest.param(
        lambda n: "# " + "<!--" * (MAX_DOC_BYTES // 32 * n - 1),
        1, ("<!--" * 50)[:MAX_HEADING_CHARS],
        id="huge comment heading",
    ),
    pytest.param(
        lambda n: ("# a" + " " * 1_125 * n + "b\n") * 200, 200, "a",
        id="headings with a long gap",
    ),
    pytest.param(
        lambda n: ("# " + "_a " * 300 * n + "\n") * 100, 100, ("_a " * 67)[:MAX_HEADING_CHARS],
        id="long headings",
    ),
    pytest.param(
        lambda n: "# x\n" + "<!--" * (MAX_DOC_BYTES // 32 * n - 2), 1, "x",
        id="huge line of comment openers",
    ),
    pytest.param(
        # The closing lines let each line of openers be read, not only the first.
        lambda n: "# x\n" + ("<!--" * 250 * n + "\n-->\n") * 40, 1, "x",
        id="lines of comment openers",
    ),
    pytest.param(
        # ``17 * n`` runs, padded so that a line is about 1,190 * n characters.
        lambda n: "# x\n" + ("".join(
            "`" * width + "a" * (69 - 17 * n // 2) for width in range(17 * n, 0, -1)
        ) + "\n") * _LINES_READ,
        1, "x",
        id="lines of backtick runs that never close",
    ),
    pytest.param(
        lambda n: "# x\n" + ("``a` `b`` ```c" * 75 * n + "\n") * _LINES_READ, 1, "x",
        id="lines of backticks",
    ),
    pytest.param(
        lambda n: "#" + " \t" * (MAX_DOC_BYTES // 16 * n - 2) + "x", 1, "",
        id="heading of blanks with no end",
    ),
    pytest.param(
        lambda n: ("#" + " \t" * 500 * n + "#\n") * 240, 240, "",
        id="lines of heading blanks",
    ),
    pytest.param(
        lambda n: ("# a" + " #" * 500 * n + "\n") * 240,
        240, ("a" + " #" * 100)[:MAX_HEADING_CHARS],
        id="lines of closing hashes",
    ),
])
def test_a_crafted_markdown_file_takes_time_in_line_with_its_size(crafted, headings, heading):
    small, large = (crafted(n).encode("utf-8") for n in (1, 8))
    assert len(large) <= MAX_DOC_BYTES

    expected = ([(heading, [])] * headings, False)
    assert assert_time_grows_with_size(_read_doc, small, large, times=8) == (expected, expected)


@pytest.mark.parametrize("lines", [
    lambda n: ":a" * (MAX_LINE_CHARS // 2 * n),
    lambda n: (":a" * 500 * n + "\n") * _LINES_READ,
    lambda n: (":a" * 500 * n + "`x`\n") * _LINES_READ,
    lambda n: ("`a`" + ":b" * 500 * n + "\n") * _LINES_READ,
], ids=["one line of roles", "lines of roles", "roles then code", "code then roles"])
def test_a_crafted_rst_file_takes_time_in_line_with_its_size(lines):
    small, large = (f"Title\n=====\n\n{lines(n)}".encode() for n in (1, 8))
    assert len(large) <= MAX_DOC_BYTES

    expected = ([("Title", [])], False)
    assert assert_time_grows_with_size(
        lambda source: _read_doc(source, "rst"), small, large, times=8,
    ) == (expected, expected)


def test_a_long_heading_is_cut():
    (section,) = _sections("# " + "Word " * 2_000 + "\n\ntext\n")
    assert len(section.heading) == MAX_HEADING_CHARS
    assert section.heading.startswith("Word Word")


def test_names_past_the_line_limit_are_not_read():
    padding = "x" * (MAX_LINE_CHARS - len("`before_cut` "))
    (section,) = _sections(f"# Intro\n\n`before_cut` {padding}`after_cut`\n")
    assert [text for text, _ in section.cites] == ["before_cut"]


def test_names_past_the_section_limit_are_not_read():
    filler = ("x" * 999 + "\n") * (MAX_SECTION_CHARS // 1_000 + 1)
    first, second = _sections(
        f"# One\n\n`early_name`\n{filler}`late_name`\n\n# Two\n\n`next_name`\n"
    )
    assert [text for text, _ in first.cites] == ["early_name"]
    # The next section starts with a fresh allowance.
    assert [text for text, _ in second.cites] == ["next_name"]


def test_a_section_keeps_at_most_fifty_names():
    names = " ".join(f"`name_{index}`" for index in range(MAX_CITES_PER_SECTION + 10))
    (section,) = _sections(f"# Intro\n\n{names}\n")
    assert len(section.cites) == MAX_CITES_PER_SECTION
    assert section.cites[-1][0] == f"name_{MAX_CITES_PER_SECTION - 1}"


def test_inline_code_spans_match_by_width():
    (section,) = _sections(
        "# Intro\n\n"
        "``code_with ` tick`` then `plain_name` and ``` wide_name ``` and "
        "`` `ticked_name` `` and \\`escaped_name`\n"
    )
    # ``ticked_name`` keeps its inner backticks, so it is no name.
    assert [text for text, _ in section.cites] == ["plain_name", "wide_name"]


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


def test_parser_reads_mdx_as_markdown(tmp_path):
    page = tmp_path / "docs" / "page.mdx"
    page.parent.mkdir()
    page.write_text(
        "---\ntitle: Page\n---\n\nimport Chart from './Chart'\n\n"
        "# Usage\n\n<Chart />\n\nCall `build_index()`.\n",
        encoding="utf-8",
    )
    parser = CodeParser(tmp_path)
    assert parser.detect_language(page) == "markdown"
    nodes, _ = parser.parse_file(page)
    section = next(n for n in nodes if n.kind == "DocSection")
    assert section.name == "#usage"
    assert section.extra["doc_cites"] == [["build_index", 11]]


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
    """Every doc link as ``(doc file, section anchor, target)``.

    The target is the symbol path, or ``file:`` and the last two parts of a
    file's path.
    """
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
        if "::" in target:
            links.add((Path(doc).name, anchor, target.split("::", 1)[1]))
        else:
            links.add((Path(doc).name, anchor, "file:" + "/".join(Path(target).parts[-2:])))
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


def test_doc_links_count_toward_no_hub_or_gap(repo):
    from code_review_graph.analysis import find_hub_nodes, find_knowledge_gaps

    store = GraphStore(get_db_path(repo))
    try:
        hubs = find_hub_nodes(store, top_n=100)
        gaps = find_knowledge_gaps(store)
        degrees = store.get_node_degrees()
        qualified = store._conn.execute(
            "SELECT qualified_name FROM nodes WHERE name = 'build_index'"
        ).fetchone()[0]
        code_edges = store._conn.execute(
            "SELECT count(*) FROM edges WHERE target_qualified = ? "
            "AND instr(extra, '\"doc_cite\"') = 0",
            (qualified,),
        ).fetchone()[0]
    finally:
        store.close()
    assert not any(hub["kind"] == "DocSection" for hub in hubs)
    hub = next(hub for hub in hubs if hub["name"] == "build_index")
    assert hub["in_degree"] == code_edges
    assert degrees[qualified][0] == code_edges
    assert not any(node["kind"] == "DocSection" for node in gaps["isolated_nodes"])
    # README names it, but only its class holds it: it is still isolated.
    assert any(node["name"] == "lookup_entry" for node in gaps["isolated_nodes"])


def test_doc_links_do_not_change_community_cohesion(repo):
    from code_review_graph.communities import detect_communities

    store = GraphStore(get_db_path(repo))
    try:
        with_links = {c["name"]: c["cohesion"] for c in detect_communities(store, min_size=1)}
        store._conn.execute("DELETE FROM edges WHERE instr(extra, '\"doc_cite\"') > 0")
        store.commit()
        without = {c["name"]: c["cohesion"] for c in detect_communities(store, min_size=1)}
    finally:
        store.close()
    assert with_links and with_links == without


def test_doc_sections_get_no_embeddings(repo):
    from unittest.mock import patch

    from code_review_graph.embeddings import EmbeddingStore

    class Provider:
        name = "test:provider"

        def __init__(self):
            self.texts: list[str] = []

        def embed(self, texts):
            self.texts.extend(texts)
            return [[1.0, 0.0] for _ in texts]

        def embed_query(self, text):
            return [1.0, 0.0]

        @property
        def dimension(self):
            return 2

    provider = Provider()
    store = GraphStore(get_db_path(repo))
    try:
        nodes = store.get_all_nodes(exclude_files=True)
        with patch("code_review_graph.embeddings.get_provider", return_value=provider):
            embeddings = EmbeddingStore(repo / "embeddings.db")
            try:
                embedded = embeddings.embed_nodes(nodes)
            finally:
                embeddings.close()
    finally:
        store.close()
    code = [n for n in nodes if n.kind != "DocSection"]
    assert any(n.kind == "DocSection" for n in nodes)
    assert embedded == len(code)
    assert not any(text.startswith("#") for text in provider.texts)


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
    result = _update(repo)
    links = _links(repo)
    assert ("README.md", "#project", "build_index") not in links
    assert ("README.md", "#project", "GraphStore.lookup_entry") in links
    # Only the edited doc's sections were checked, not guide.rst.
    assert result["doc_links"]["sections"] == 2


def test_update_that_adds_or_removes_no_symbol_checks_no_section(repo):
    _write(repo, "pkg/core.py", CORE.replace("list(items)", "tuple(items)"))
    _commit(repo, "body only")
    result = _update(repo)
    assert result["doc_links"]["sections"] == 0
    assert len(_links(repo)) == 5


def test_update_links_a_name_that_becomes_unique(repo):
    # ``double_it()`` names two functions, so it has no link and no edge to
    # find it by; removing one must still make the link.
    (repo / "pkg" / "dup.py").unlink()
    _commit(repo, "delete dup.py")
    result = _update(repo)
    assert 0 < result["doc_links"]["sections"] < 4
    links = _links(repo)
    store = GraphStore(get_db_path(repo))
    try:
        targets = {
            row[0] for row in store._conn.execute(
                "SELECT target_qualified FROM edges WHERE kind = 'REFERENCES' "
                "AND source_qualified LIKE '%README.md::#helpers'"
            )
        }
    finally:
        store.close()
    assert ("README.md", "#helpers", "double_it") in links
    assert len(targets) == 1 and next(iter(targets)).endswith("other.py::double_it")


def test_link_pass_removes_only_doc_links(repo):
    store = GraphStore(get_db_path(repo))
    try:
        section, readme = store._conn.execute(
            "SELECT qualified_name, file_path FROM nodes "
            "WHERE kind = 'DocSection' AND name = '#project'"
        ).fetchone()
        store._conn.execute(
            "INSERT INTO edges (kind, source_qualified, target_qualified, file_path, "
            "line, extra, updated_at) VALUES ('REFERENCES', ?, 'elsewhere::thing', ?, "
            "1, '{}', 0)",
            (section, readme),
        )
        store.commit()
        link_doc_sections(store)
        kept = store._conn.execute(
            "SELECT count(*) FROM edges WHERE target_qualified = 'elsewhere::thing'"
        ).fetchone()[0]
    finally:
        store.close()
    assert kept == 1
    assert len(_links(repo)) == 5


def _drop_doc_links(store: GraphStore) -> None:
    store._conn.execute(
        "DELETE FROM edges WHERE kind = 'REFERENCES' AND instr(extra, ?) > 0",
        (f'"{DOC_CITE_KEY}"',),
    )
    store.commit()


def test_link_pass_writes_its_links_in_one_transaction(repo):
    store = GraphStore(get_db_path(repo))
    statements: list[str] = []
    try:
        _drop_doc_links(store)
        store._conn.set_trace_callback(statements.append)
        stats = link_doc_sections(store)
        store._conn.set_trace_callback(None)
    finally:
        store.close()
    assert stats["added"] == 5
    writes = [i for i, sql in enumerate(statements) if sql.startswith("INSERT INTO edges")]
    begins = [i for i, sql in enumerate(statements) if sql.startswith("BEGIN")]
    commits = [i for i, sql in enumerate(statements) if sql.startswith("COMMIT")]
    # Without it every row is its own commit and disk sync (issue #721).
    assert len(begins) == 1 and len(commits) == 1
    assert begins[0] < writes[0] and writes[-1] < commits[0]


def test_link_pass_writes_nothing_when_a_write_fails(repo):
    store = GraphStore(get_db_path(repo))
    try:
        _drop_doc_links(store)
        # The third doc link written fails, after two went in.
        store._conn.execute(
            "CREATE TEMP TRIGGER fail_third BEFORE INSERT ON main.edges "
            "WHEN instr(NEW.extra, '\"doc_cite\"') > 0 AND (SELECT count(*) FROM edges "
            "WHERE instr(extra, '\"doc_cite\"') > 0) >= 2 "
            "BEGIN SELECT RAISE(ABORT, 'write failed'); END"
        )
        with pytest.raises(sqlite3.Error):
            link_doc_sections(store)
        assert not store._conn.in_transaction
        store._conn.execute("DROP TRIGGER fail_third")
    finally:
        store.close()
    assert _links(repo) == set()


def test_update_links_an_mdx_doc(repo):
    _write(repo, "docs/page.mdx", "import X from './x'\n\n# Page\n\nSee `GraphStore`.\n")
    _commit(repo, "mdx page")
    _update(repo)
    assert ("page.mdx", "#page", "GraphStore") in _links(repo)


# ---------------------------------------------------------------------------
# Names that must not link
# ---------------------------------------------------------------------------


def test_names_in_test_files_never_link(repo):
    _write(
        repo, "tests/test_core.py",
        "import pytest\n\n\n@pytest.fixture\ndef communities():\n    return []\n\n\n"
        "def fixture_helper():\n    return 1\n\n\n"
        "def build_index():\n    return None\n",
    )
    _write(
        repo, "docs/schema.md",
        "# Indexes\n\n`communities(parent_id)`, `communities()` and `fixture_helper`.\n",
    )
    _commit(repo, "tests and schema doc")
    _update(repo)
    links = _links(repo)
    assert not any(doc == "schema.md" for doc, _, _ in links)
    # ``build_index`` in a test file does not make the README cite ambiguous.
    assert ("README.md", "#project", "build_index") in links


def test_removing_a_test_function_lists_no_doc(repo):
    _write(repo, "tests/test_core.py", "def fixture_helper():\n    return 1\n")
    _write(repo, "docs/testing.md", "# Testing\n\nUse `fixture_helper`.\n")
    _commit(repo, "test helper and doc")
    _update(repo)
    _write(repo, "tests/test_core.py", "def other_helper():\n    return 1\n")
    _commit(repo, "remove the helper")
    _update(repo)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    assert result["doc_sections"] == []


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


def test_doc_links_are_not_coupling(repo):
    _change_build_index(repo)
    store = GraphStore(get_db_path(repo))
    try:
        report = analyze_changes(
            store, ["pkg/core.py"], repo_root=str(repo), base="HEAD~1",
        )
        # The changed files feed only the impact section.
        details = build_change_details(store, report, ["coupling"], changed_files=[])
    finally:
        store.close()
    # The docs do name the changed function, yet that is not coupling.
    assert report["doc_sections"]
    sources = [edge["source"] for edge in details["coupling"]["edges"]]
    assert not any(".md::" in source or ".rst::" in source for source in sources)
    assert details["coupling"]["cross_language"] == 0


def test_detect_changes_reads_each_old_file_once(repo, monkeypatch):
    from code_review_graph import changes

    _write(repo, "pkg/core.py", CORE.split("\n\n\nclass")[0] + "\n")
    _commit(repo, "remove GraphStore")
    _update(repo)
    reads: list[str] = []
    real = changes._old_side_nodes

    def counting(parser, repo_root, base, old_path, parse_path):
        reads.append(old_path)
        return real(parser, repo_root, base, old_path, parse_path)

    monkeypatch.setattr(changes, "_old_side_nodes", counting)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    # The deletion review read core.py; the doc lookup used what it read.
    assert reads == ["pkg/core.py"]
    assert result["doc_sections_total"] == 2


def test_detect_changes_reads_no_old_file_when_the_diff_only_adds(repo, monkeypatch):
    from code_review_graph import changes

    _write(repo, "pkg/core.py", CORE + "\n\ndef extra():\n    return build_index([])\n")
    _write(repo, "pkg/fresh.py", "def fresh():\n    return 1\n")
    _commit(repo, "add lines and a file, remove none")
    _update(repo)
    reads: list[str] = []
    real = changes._parse_old_side

    def counting(parser, parse_path, source, old_path):
        reads.append(old_path)
        return real(parser, parse_path, source, old_path)

    monkeypatch.setattr(changes, "_parse_old_side", counting)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    # The new lines leave the old ones' parse alone, and the new file had no
    # old side, so no old side is parsed in full.
    assert reads == []
    assert result["status"] == "ok"
    assert not any(entry.get("cites_removed") for entry in result["doc_sections"])


HIDE_CASES = {
    "python-string": (
        "pkg/shapes.py",
        "def build_shape(items):\n    return list(items)\n\n\ndef keep_shape():\n    return 1\n",
        '"""\ndef build_shape(items):\n    return list(items)\n"""\n\n\n'
        "def keep_shape():\n    return 1\n",
        "build_shape",
    ),
    "js-block-comment": (
        "web/app.js",
        "function buildTree(items) {\n  return items;\n}\n\n"
        "function keepTree() {\n  return 1;\n}\n",
        "/*\nfunction buildTree(items) {\n  return items;\n}\n*/\n\n"
        "function keepTree() {\n  return 1;\n}\n",
        "buildTree",
    ),
}


@pytest.mark.parametrize("case", sorted(HIDE_CASES))
def test_detect_changes_lists_a_doc_when_added_lines_hide_its_symbol(repo, case):
    path, before, after, name = HIDE_CASES[case]
    _write(repo, path, before)
    _write(repo, "docs/hide.md", f"# Hide\n\nCall `{name}()` first.\n")
    _commit(repo, "add code and a doc")
    _update(repo)
    # Only lines are added, but they turn the function into a string or a comment.
    _write(repo, path, after)
    _commit(repo, "hide the function")
    _update(repo)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    removed = {
        Path(entry["file"]).name: entry.get("cites_removed")
        for entry in result["doc_sections"]
    }
    assert removed == {"hide.md": [name]}


SHAPE_PY = "def first():\n    return 1\n\n\ndef second():\n    return 2\n"
SHAPE_JS = "function first() {\n  return 1;\n}\n"


@pytest.mark.parametrize(
    ("language", "old", "new", "blocks", "expected"),
    [
        ("python", SHAPE_PY, "# note\n" + SHAPE_PY, [(1, 1)], True),
        ("python", SHAPE_PY, SHAPE_PY + "\n\ndef later():\n    return 3\n", [(7, 10)], True),
        (
            "python", "def first():\n    x = 1\n    return x\n",
            "def first():\n    x = 1\n    y = 2\n    return x\n", [(3, 3)], True,
        ),
        ("javascript", SHAPE_JS, SHAPE_JS + "function later() {}", [(4, 4)], True),
        # The new lines open and close a string, a comment or a block.
        ("python", SHAPE_PY, '"""\n' + SHAPE_PY + '"""\n', [(1, 1), (8, 8)], False),
        ("javascript", SHAPE_JS, "/*\n" + SHAPE_JS + "*/\n", [(1, 1), (5, 5)], False),
        ("typescript", SHAPE_JS, "namespace N {\n" + SHAPE_JS + "}\n", [(1, 1), (5, 5)], False),
        # A syntax error, and a new file that is not the old one plus these lines.
        ("python", SHAPE_PY, "x = (\n" + SHAPE_PY, [(1, 1)], False),
        ("python", SHAPE_PY, "# note\n" + SHAPE_PY.replace("1", "9"), [(1, 1)], False),
        ("python", SHAPE_PY, "# note\n" + SHAPE_PY, [(1, 1), (1, 1)], False),
    ],
)
def test_added_lines_keep_shape(tmp_path, language, old, new, blocks, expected):
    from code_review_graph.changes import _added_lines_keep_shape

    ts_parser = CodeParser(tmp_path)._get_parser(language)
    assert ts_parser is not None
    assert _added_lines_keep_shape(ts_parser, old.encode(), new.encode(), blocks) is expected


def _shape_alike(repo: Path, relative: str, added_lines: str) -> set[str]:
    """What the quick parse check finds alike for one file that gained lines."""
    from code_review_graph.changes import _old_lines_parse_alike, _parse_unified_diff
    from code_review_graph.constants import normalize_file_path

    count = added_lines.count("\n")
    diff = _parse_unified_diff(
        f"diff --git a/{relative} b/{relative}\n--- a/{relative}\n+++ b/{relative}\n"
        f"@@ -7,0 +8,{count} @@\n" + "".join(f"+{line}\n" for line in added_lines.splitlines())
    ).remapped(repo)
    path = normalize_file_path(repo / relative)
    store = GraphStore(get_db_path(repo))
    try:
        return _old_lines_parse_alike(
            store, CodeParser(repo), str(repo), "HEAD", diff, [path],
        )[0]
    finally:
        store.close()


ADDED = "\n\ndef extra():\n    return 1\n"


def test_shape_check_reads_only_a_plain_file_inside_the_repo(repo, tmp_path, monkeypatch):
    from code_review_graph import changes

    core = repo / "pkg" / "core.py"
    core.write_text(CORE + ADDED, encoding="utf-8")
    assert len(_shape_alike(repo, "pkg/core.py", ADDED)) == 1
    # A symlink is never read, whether it leads out of the repository or not.
    outside = tmp_path / "outside.py"
    outside.write_text(CORE + ADDED, encoding="utf-8")
    inside = repo / "pkg" / "copy.py"
    inside.write_text(CORE + ADDED, encoding="utf-8")
    for target in (outside, inside):
        core.unlink()
        try:
            core.symlink_to(target)
        except OSError:
            pytest.skip("symlinks need extra rights here")
        assert _shape_alike(repo, "pkg/core.py", ADDED) == set()
    # Nor is a file past the size cap.
    core.unlink()
    core.write_text(CORE + ADDED, encoding="utf-8")
    monkeypatch.setattr(changes, "_MAX_SHAPE_CHECK_BYTES", 16)
    assert _shape_alike(repo, "pkg/core.py", ADDED) == set()


def test_shape_check_reads_no_file_the_graph_does_not_hold(repo, monkeypatch):
    from code_review_graph import changes

    # Committed but never built, so the graph does not hold it.
    _write(repo, "pkg/late.py", CORE)
    _commit(repo, "add a file the graph has not seen")
    _write(repo, "pkg/late.py", CORE + ADDED)
    reads: list[str] = []
    monkeypatch.setattr(
        changes, "_working_file_bytes", lambda root, path: reads.append(path),
    )
    assert _shape_alike(repo, "pkg/late.py", ADDED) == set()
    assert reads == []


def test_a_file_with_no_extension_is_known_by_its_first_line_only_when_plain(repo, tmp_path):
    from code_review_graph.changes import _changed_file_language
    from code_review_graph.constants import normalize_file_path

    parser = CodeParser(repo)
    _write(repo, "bin/tool", "#!/usr/bin/env python3\nprint(1)\n")
    tool = normalize_file_path(repo / "bin" / "tool")
    assert _changed_file_language(parser, str(repo), tool) == "python"
    # The same first line behind a link is not read, inside the repo or out.
    outside = tmp_path / "outside"
    outside.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    for name, target in (("out", outside), ("in", repo / "bin" / "tool")):
        link = repo / "bin" / name
        try:
            link.symlink_to(target)
        except OSError:
            pytest.skip("symlinks need extra rights here")
        assert _changed_file_language(parser, str(repo), normalize_file_path(link)) is None


def _detect_without_waiting_on(repo: Path, pipe: Path) -> dict:
    """detect-changes, failing at once if it waits to open or read *pipe*."""
    result: dict = {}
    worker = threading.Thread(
        target=lambda: result.update(detect_changes_func(base="HEAD~1", repo_root=str(repo))),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=30)
    if worker.is_alive():
        try:
            # Let the stuck open finish, so the thread ends.
            os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        pytest.fail("detect-changes waited on a pipe a committed link leads to")
    return result


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
@pytest.mark.parametrize("old_target", [None, os.devnull], ids=["new-link", "retargeted-link"])
def test_detect_changes_never_opens_a_link_with_no_extension(repo, tmp_path, old_target):
    # A link with no extension sends the language check to the file's first
    # line. Read through the link, a pipe blocks for ever; under the MCP
    # server, /dev/stdin is the client's own requests.
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    link = repo / "bin" / "run"
    link.parent.mkdir()
    try:
        if old_target is not None:
            link.symlink_to(old_target)
            _commit(repo, "add a link")
            _update(repo)
            link.unlink()
        link.symlink_to(pipe)
    except OSError:
        pytest.skip("symlinks need extra rights here")
    _commit(repo, "point the link at a pipe")
    _update(repo)
    result = _detect_without_waiting_on(repo, pipe)
    assert result["status"] == "ok"


def test_blobs_at_reads_old_files_in_one_call(repo):
    from code_review_graph.changes import _blobs_at

    blobs = _blobs_at(str(repo), "HEAD", ["pkg/core.py", "pkg/none.py", "a b blob 5.py"])
    assert blobs == {"pkg/core.py": CORE.encode(), "pkg/none.py": None, "a b blob 5.py": None}
    assert _blobs_at(str(repo), "HEAD;rm", ["pkg/core.py"]) is None


def test_diff_marks_files_whose_hunks_remove_no_line():
    from code_review_graph.changes import _parse_unified_diff
    from code_review_graph.constants import normalize_file_path

    diff = (
        "diff --git a/added.py b/added.py\n"
        "--- a/added.py\n+++ b/added.py\n"
        "@@ -3,0 +4,2 @@\n+a\n+b\n"
        "diff --git a/edited.py b/edited.py\n"
        "--- a/edited.py\n+++ b/edited.py\n"
        "@@ -1,0 +2 @@\n+c\n"
        "@@ -5 +6 @@\n-d\n+e\n"
        "diff --git a/new.py b/new.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n+++ b/new.py\n"
        "@@ -0,0 +1 @@\n+f\n"
        "diff --git a/old.py b/moved.py\n"
        "--- a/old.py\n+++ b/moved.py\n"
        "@@ -2,0 +3 @@\n+g\n"
    )
    ranges = _parse_unified_diff(diff)
    # A renamed file is read too: its symbols now have other names.
    assert ranges.additions_only == {"added.py", "new.py"}
    root = Path("/repo")
    assert ranges.remapped(root).additions_only == {
        normalize_file_path(root / "added.py"), normalize_file_path(root / "new.py"),
    }


def test_detect_changes_skips_a_doc_the_change_also_edits(repo):
    _write(repo, "pkg/core.py", CORE.replace("list(items)", "sorted(items)"))
    _write(repo, "README.md", README.replace("first", "before anything"))
    _commit(repo, "code and doc")
    _update(repo)
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    assert _doc_files(result["doc_sections"]) == [("guide.rst", 4)]


# ---------------------------------------------------------------------------
# Many symbols with one name
# ---------------------------------------------------------------------------

_SAME_NAMED = 1_000


def _same_named(index: int) -> str:
    return f"/r/q{index}/m.py::Foo"


def _store_same_named_graph(
    tmp_path: Path, *, with_symbols: bool, same_named: int = _SAME_NAMED,
) -> GraphStore:
    """*same_named* classes named ``Foo``, and a doc whose names each end one.

    The doc has a section for every two classes, and each section names 50.
    """
    store = GraphStore(tmp_path / f"graph-{same_named}.db")
    batch: list[tuple[str, list[NodeInfo], list, str]] = []
    if with_symbols:
        for index in range(same_named):
            path = f"/r/q{index}/m.py"
            batch.append((path, [
                NodeInfo(kind="File", name=path, file_path=path, line_start=1,
                         line_end=2, language="python"),
                NodeInfo(kind="Class", name="Foo", file_path=path, line_start=1,
                         line_end=2, language="python"),
            ], [], ""))
    readme = "/r/README.md"
    sections = same_named // 2
    nodes = [NodeInfo(kind="File", name=readme, file_path=readme, line_start=1,
                      line_end=sections, language="markdown")]
    for section in range(sections):
        cites = [
            [f"q{(section * MAX_CITES_PER_SECTION + i) % same_named}.m.Foo", section + 1]
            for i in range(MAX_CITES_PER_SECTION)
        ]
        nodes.append(NodeInfo(
            kind="DocSection", name=f"#s{section}", file_path=readme,
            line_start=section + 1, line_end=section + 1, language="markdown",
            extra={"docstring": f"S{section}", DOC_CITES_KEY: cites},
        ))
    batch.append((readme, nodes, [], ""))
    store.store_file_batch(batch)
    return store


def test_time_to_link_same_named_symbols_grows_with_their_number(tmp_path, monkeypatch):
    """Checking each name against each "Foo" would take 25 million checks here."""
    monkeypatch.delenv(DOC_LINKS_ENV, raising=False)
    small, large = (
        _store_same_named_graph(tmp_path, with_symbols=True, same_named=count)
        for count in (_SAME_NAMED // 8, _SAME_NAMED)
    )
    with small, large:
        written = assert_time_grows_with_size(
            link_doc_sections, small, large, times=8,
            # So that each run writes every link again.
            reset=lambda store: store._conn.execute("DELETE FROM edges"),
        )
        # The links are there now, so this times the search without the writes.
        kept = assert_time_grows_with_size(link_doc_sections, small, large, times=8)
        targets = {
            row[0] for row in large._conn.execute(
                "SELECT target_qualified FROM edges WHERE kind = 'REFERENCES'"
            )
        }

    names = [_SAME_NAMED // 16 * MAX_CITES_PER_SECTION, _SAME_NAMED // 2 * MAX_CITES_PER_SECTION]
    for answers in (written, kept):
        assert [stats["cites"] for stats in answers] == names
        assert [stats["links"] for stats in answers] == names
    assert [stats["added"] for stats in written] == names
    assert [stats["added"] for stats in kept] == [0, 0]
    assert targets == {_same_named(index) for index in range(_SAME_NAMED)}


def test_time_to_find_docs_naming_removed_symbols_grows_with_their_number(tmp_path):
    small, large = (
        (
            _store_same_named_graph(tmp_path, with_symbols=False, same_named=count),
            [(_same_named(index), "Foo") for index in range(count)],
        )
        for count in (_SAME_NAMED // 8, _SAME_NAMED)
    )
    with small[0], large[0]:
        answers = assert_time_grows_with_size(
            lambda given: sections_citing_removed(*given), small, large, times=8,
        )

    assert [len(sections) for sections in answers] == [_SAME_NAMED // 16, _SAME_NAMED // 2]
    for sections in answers:
        assert all(len(s.cites_removed) == MAX_CITES_PER_SECTION for s in sections)


def test_detect_changes_matches_a_bounded_number_of_removed_names(tmp_path, monkeypatch):
    seen: list[int] = []

    def counting(store, removed, *, skip=()):
        seen.append(len(removed))
        return []

    monkeypatch.setattr(changes_module, "sections_citing_removed", counting)
    removed = [(_same_named(index), "Foo") for index in range(5 * _SAME_NAMED)]
    store = GraphStore(tmp_path / "graph.db")
    try:
        changes_module._doc_sections_for_change(store, [], removed)
    finally:
        store.close()
    assert seen == [changes_module._MAX_DOC_REMOVED_NAMES]


# ---------------------------------------------------------------------------
# File paths
# ---------------------------------------------------------------------------


def _doc_links_from(repo: Path, doc: str) -> set[tuple[str, str]]:
    return {(anchor, target) for name, anchor, target in _links(repo) if name == doc}


def test_a_file_path_links_to_the_one_file_it_ends(repo):
    _write(repo, "lib/other.py", "VALUE = 1\n")
    _write(
        repo, "docs/files.md",
        "# Files\n\nSee `pkg/core.py` and `./pkg/dup.py`.\n\n"
        "# Vague\n\n`other.py` fits two files and `pkg/other.py` one; "
        "`gone.py` fits none.\n",
    )
    _commit(repo, "a doc that names files")
    _update(repo)
    assert _doc_links_from(repo, "files.md") == {
        ("#files", "file:pkg/core.py"),
        ("#files", "file:pkg/dup.py"),
        ("#vague", "file:pkg/other.py"),
    }


def test_update_links_a_file_path_once_the_file_exists(repo):
    _write(repo, "docs/files.md", "# Files\n\nSee `pkg/later.py`.\n")
    _commit(repo, "doc first")
    _update(repo)
    assert _doc_links_from(repo, "files.md") == set()
    _write(repo, "pkg/later.py", "def later_fn():\n    return 1\n")
    _commit(repo, "then the file")
    result = _update(repo)
    assert _doc_links_from(repo, "files.md") == {("#files", "file:pkg/later.py")}
    # Only the section that names the new file was checked.
    assert result["doc_links"]["sections"] == 1


def test_detect_changes_lists_docs_that_name_a_moved_file(repo):
    _write(repo, "docs/files.md", "# Files\n\nThe index lives in `pkg/core.py`.\n")
    _commit(repo, "a doc that names a file")
    _update(repo)
    assert _doc_links_from(repo, "files.md") == {("#files", "file:pkg/core.py")}
    _git(repo, "mv", "pkg/core.py", "pkg/engine.py")
    _commit(repo, "move core.py")
    _update(repo)
    assert _doc_links_from(repo, "files.md") == set()
    result = detect_changes_func(base="HEAD~1", repo_root=str(repo))
    entry = next(e for e in result["doc_sections"] if e["file"].endswith("files.md"))
    assert entry["cites_removed"] == ["pkg/core.py"]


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
