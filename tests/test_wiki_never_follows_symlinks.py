"""The wiki never reads or writes through a link in its folder.

A repository can commit symlinks under ``.code-review-graph/wiki/``, or make
``.code-review-graph`` or ``wiki`` itself a link. ``generate_wiki`` used to
write through such a link, so it changed (or created) the file the link
pointed at, and ``get_wiki_page`` read through one, so it returned a file
from outside the wiki. These tests pin that both now stay inside the wiki
folder: a link at a page name is swapped for a real file, a linked folder is
refused, and a read never returns what a link points at.

Every test that makes a symlink is skipped where the platform will not let
the user create one (Windows without the privilege).

Added in PR #1268.
"""

from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

import pytest

import code_review_graph.wiki as wiki_mod
from code_review_graph.errors import CodeReviewGraphError
from code_review_graph.graph import GraphStore
from code_review_graph.tools import docs as docs_module
from code_review_graph.wiki import (
    _generate_community_page,
    generate_wiki,
    get_wiki_page,
)

_OUTSIDE_TEXT = "outside file, must not change\n"

_COMMUNITIES = [
    {
        "name": "Core", "size": 3, "cohesion": 0.5,
        "dominant_language": "python",
        "description": "Directory-based community: core",
        "members": [], "member_qns": set(),
    },
    {
        "name": "Parser Helpers", "size": 2, "cohesion": 0.4,
        "dominant_language": "python",
        "description": "Directory-based community: parser",
        "members": [], "member_qns": set(),
    },
]


def _symlink(target: Path, link: Path, *, is_dir: bool = False) -> None:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


@pytest.fixture
def store(tmp_path):
    db = GraphStore(tmp_path / "graph.db")
    yield db
    db.close()


@pytest.fixture
def communities(monkeypatch):
    monkeypatch.setattr(wiki_mod, "get_communities", lambda store: _COMMUNITIES)
    return _COMMUNITIES


@pytest.fixture
def outside(tmp_path) -> Path:
    folder = tmp_path / "outside"
    folder.mkdir()
    return folder


@pytest.fixture
def wiki(tmp_path) -> Path:
    folder = tmp_path / "data" / "wiki"
    folder.mkdir(parents=True)
    return folder


def _is_plain_file(path: Path) -> bool:
    return stat.S_ISREG(os.lstat(path).st_mode)


# ---------------------------------------------------------------------------
# generate_wiki
# ---------------------------------------------------------------------------


def test_index_link_is_replaced_and_its_target_left_alone(
    store, communities, wiki, outside,
):
    target = outside / "profile"
    target.write_text(_OUTSIDE_TEXT, encoding="utf-8")
    _symlink(target, wiki / "index.md")

    generate_wiki(store, wiki)

    assert target.read_text(encoding="utf-8") == _OUTSIDE_TEXT
    index = wiki / "index.md"
    assert _is_plain_file(index)
    assert index.read_text(encoding="utf-8").startswith("# Code Wiki")


def test_index_link_is_replaced_even_when_forced(store, communities, wiki, outside):
    target = outside / "profile"
    target.write_text(_OUTSIDE_TEXT, encoding="utf-8")
    _symlink(target, wiki / "index.md")

    generate_wiki(store, wiki, force=True)

    assert target.read_text(encoding="utf-8") == _OUTSIDE_TEXT
    assert _is_plain_file(wiki / "index.md")


def test_page_link_is_replaced_and_its_target_left_alone(
    store, communities, wiki, outside,
):
    target = outside / "hook"
    target.write_text(_OUTSIDE_TEXT, encoding="utf-8")
    _symlink(target, wiki / "core.md")

    generate_wiki(store, wiki)

    assert target.read_text(encoding="utf-8") == _OUTSIDE_TEXT
    page = wiki / "core.md"
    assert _is_plain_file(page)
    assert page.read_text(encoding="utf-8").startswith("# Core")


def test_page_link_with_the_same_text_is_still_replaced(
    store, communities, wiki, outside,
):
    """A link whose target already holds the page text is not 'unchanged'."""
    expected = _generate_community_page(store, _COMMUNITIES[0])
    target = outside / "same"
    target.write_text(expected, encoding="utf-8")
    _symlink(target, wiki / "core.md")

    generate_wiki(store, wiki)

    assert _is_plain_file(wiki / "core.md")


def test_dangling_page_link_creates_nothing_outside(store, communities, wiki, outside):
    missing = outside / "new-file"
    _symlink(missing, wiki / "core.md")
    _symlink(outside / "new-index", wiki / "index.md")

    generate_wiki(store, wiki)

    assert not missing.exists()
    assert not (outside / "new-index").exists()
    assert _is_plain_file(wiki / "core.md")
    assert _is_plain_file(wiki / "index.md")


def test_linked_wiki_folder_is_refused(store, communities, tmp_path, outside):
    data = tmp_path / "data"
    data.mkdir()
    _symlink(outside, data / "wiki", is_dir=True)

    with pytest.raises(CodeReviewGraphError, match="link"):
        generate_wiki(store, data / "wiki")

    assert list(outside.iterdir()) == []


def test_normal_pages_generate_read_back_and_count_right(store, communities, wiki):
    first = generate_wiki(store, wiki)
    assert first == {"pages_generated": 3, "pages_updated": 0, "pages_unchanged": 0}

    second = generate_wiki(store, wiki)
    assert second == {"pages_generated": 0, "pages_updated": 0, "pages_unchanged": 3}

    (wiki / "core.md").write_text("stale", encoding="utf-8")
    third = generate_wiki(store, wiki)
    assert third == {"pages_generated": 0, "pages_updated": 1, "pages_unchanged": 2}

    forced = generate_wiki(store, wiki, force=True)
    assert forced["pages_generated"] + forced["pages_updated"] == 3

    page = get_wiki_page(wiki, "Core")
    assert page is not None and page.startswith("# Core")
    assert get_wiki_page(wiki, "index.md") is not None

    # No temporary file is left behind.
    assert sorted(p.name for p in wiki.iterdir()) == [
        "core.md", "index.md", "parser-helpers.md",
    ]


def test_pages_keep_the_usual_file_mode(store, communities, wiki):
    if os.name == "nt":
        pytest.skip("POSIX file modes")
    reference = wiki.parent / "reference.txt"
    reference.write_text("x", encoding="utf-8")

    generate_wiki(store, wiki)

    want = stat.S_IMODE(os.stat(reference).st_mode)
    for page in wiki.iterdir():
        assert stat.S_IMODE(os.stat(page).st_mode) == want, page.name


def test_description_with_a_line_break_stays_on_one_line(store):
    community = {
        "name": "Odd", "size": 1, "cohesion": 0.0, "dominant_language": "",
        "description": "Directory-based community: odd\nPATH=/somewhere\n# Heading",
        "members": [], "member_qns": set(),
    }

    page = _generate_community_page(store, community)

    lines = page.splitlines()
    assert "PATH=/somewhere" not in lines
    assert "# Heading" not in lines
    assert "Directory-based community: odd PATH=/somewhere # Heading" in lines


# ---------------------------------------------------------------------------
# get_wiki_page
# ---------------------------------------------------------------------------


def _outside_page(outside: Path, name: str = "secret.md") -> Path:
    path = outside / name
    path.write_text("TOKEN=outside\n", encoding="utf-8")
    return path


def test_read_skips_a_linked_slug_page(wiki, outside):
    _symlink(_outside_page(outside), wiki / "core.md")

    assert get_wiki_page(wiki, "core") is None


def test_read_skips_a_linked_exact_name(wiki, outside):
    _symlink(_outside_page(outside, "notes.txt"), wiki / "notes.txt")

    assert get_wiki_page(wiki, "notes.txt") is None


def test_read_skips_a_linked_partial_match(wiki, outside):
    _symlink(_outside_page(outside), wiki / "my-core-page.md")

    assert get_wiki_page(wiki, "core") is None


def test_partial_match_still_finds_a_real_page_next_to_a_link(wiki, outside):
    _symlink(_outside_page(outside), wiki / "a-core-link.md")
    (wiki / "b-core-page.md").write_text("# Real\n", encoding="utf-8")

    assert get_wiki_page(wiki, "core") == "# Real\n"


def test_read_refuses_names_that_leave_the_wiki(wiki, tmp_path, outside):
    page = _outside_page(outside)
    (tmp_path / "data" / "beside.md").write_text("beside\n", encoding="utf-8")

    assert get_wiki_page(wiki, "../beside.md") is None
    assert get_wiki_page(wiki, "../../outside/secret.md") is None
    assert get_wiki_page(wiki, str(page)) is None
    assert get_wiki_page(wiki, str(page.resolve())) is None


def test_read_through_a_linked_wiki_folder_returns_nothing(tmp_path, outside):
    _outside_page(outside, "core.md")
    _outside_page(outside, "secret.md")
    data = tmp_path / "data"
    data.mkdir()
    _symlink(outside, data / "wiki", is_dir=True)

    for name in ("core", "core.md", "secret.md", "secret", "../outside/secret.md"):
        assert get_wiki_page(data / "wiki", name) is None, name


def test_read_of_a_missing_wiki_folder_returns_nothing(tmp_path):
    assert get_wiki_page(tmp_path / "absent", "core") is None


def test_a_failed_read_keeps_the_page_name_out_of_the_log(wiki, caplog):
    """The caller picks the page name, so a read that fails does not log it."""
    name = "private-name-7f3a.md"

    with caplog.at_level(logging.DEBUG, logger="code_review_graph.wiki"):
        assert get_wiki_page(wiki, name) is None

    reads = [r.getMessage() for r in caplog.records if "cannot read" in r.getMessage()]
    assert reads, "a missing page should still log that the read failed"
    assert "private-name" not in caplog.text


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def test_generate_wiki_tool_leaves_a_linked_index_target_alone(
    repo, communities, outside,
):
    wiki = repo / ".code-review-graph" / "wiki"
    wiki.mkdir(parents=True)
    target = outside / "profile"
    target.write_text(_OUTSIDE_TEXT, encoding="utf-8")
    _symlink(target, wiki / "index.md")
    _symlink(outside / "created", wiki / "core.md")

    result = docs_module.generate_wiki_func(repo_root=str(repo))

    assert result["status"] == "ok", result
    assert target.read_text(encoding="utf-8") == _OUTSIDE_TEXT
    assert not (outside / "created").exists()
    assert _is_plain_file(wiki / "index.md")
    assert _is_plain_file(wiki / "core.md")


def test_get_wiki_page_tool_does_not_read_a_linked_page(repo, outside):
    wiki = repo / ".code-review-graph" / "wiki"
    wiki.mkdir(parents=True)
    _symlink(_outside_page(outside), wiki / "core.md")

    result = docs_module.get_wiki_page_func("core", repo_root=str(repo))

    assert result["status"] == "not_found", result
    assert "TOKEN" not in str(result)


def test_wiki_tools_refuse_a_linked_data_folder(repo, communities, outside):
    _outside_page(outside, "core.md")
    (outside / "wiki").mkdir()
    _outside_page(outside / "wiki", "core.md")
    _symlink(outside, repo / ".code-review-graph", is_dir=True)

    read = docs_module.get_wiki_page_func("core", repo_root=str(repo))
    assert read["status"] == "not_found", read
    assert "TOKEN" not in str(read)

    before = sorted(p.name for p in (outside / "wiki").iterdir())
    written = docs_module.generate_wiki_func(repo_root=str(repo))
    assert written["status"] == "error", written
    assert "link" in written["error"]
    assert sorted(p.name for p in (outside / "wiki").iterdir()) == before


def test_wiki_tools_still_work_in_a_plain_repo(repo, communities):
    written = docs_module.generate_wiki_func(repo_root=str(repo))
    assert written["status"] == "ok", written
    assert written["pages_generated"] == 3

    read = docs_module.get_wiki_page_func("Parser Helpers", repo_root=str(repo))
    assert read["status"] == "ok", read
    assert read["content"].startswith("# Parser Helpers")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _run_wiki_cli(repo: Path, monkeypatch, capsys) -> tuple[int, str]:
    from code_review_graph import cli

    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.argv", ["code-review-graph", "wiki", "--repo", str(repo)])
    code = 0
    try:
        cli.main()
    except SystemExit as exc:
        code = int(exc.code or 0)
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def test_wiki_command_refuses_a_linked_data_folder(
    repo, communities, outside, monkeypatch, capsys,
):
    real = outside / "data"
    real.mkdir()
    GraphStore(real / "graph.db").close()
    _symlink(real, repo / ".code-review-graph", is_dir=True)

    code, output = _run_wiki_cli(repo, monkeypatch, capsys)

    assert code == 1, output
    assert "Error:" in output and "link" in output, output
    assert not (real / "wiki").exists()


def test_wiki_command_still_writes_a_plain_wiki(repo, communities, monkeypatch, capsys):
    data = repo / ".code-review-graph"
    data.mkdir()
    GraphStore(data / "graph.db").close()

    code, output = _run_wiki_cli(repo, monkeypatch, capsys)

    assert code == 0, output
    assert _is_plain_file(data / "wiki" / "index.md")
    assert _is_plain_file(data / "wiki" / "core.md")
