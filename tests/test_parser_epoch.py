"""A graph records which parser wrote its rows, and an update acts on a change.

Every full build writes ``parser_epoch``, the tree-sitter-language-pack
version and the code-review-graph version to the graph's metadata. When the
epoch or the grammars differ from the running copy's, ``update`` re-parses
every file once, or warns and asks for ``build`` when that would be slow. A
new code-review-graph version alone changes nothing, a graph with no record is
"unknown" (warned about, never rebuilt by ``update``), and a graph a newer copy
built is left alone so two copies cannot take turns re-parsing everything.
"""

from __future__ import annotations

import importlib.metadata
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from code_review_graph import __version__, cli, doctor, parser_epoch
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, get_db_path, incremental_update
from code_review_graph.parser_epoch import (
    CURRENT,
    NEWER,
    OUTDATED,
    UNKNOWN,
    check_parser_record,
)
from code_review_graph.tools.build import build_or_update_graph
from code_review_graph.tools.query import list_graph_stats

GRAMMAR = importlib.metadata.version("tree-sitter-language-pack")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git", "-c", "user.email=t@example.invalid", "-c", "user.name=T",
            "-c", "commit.gpgsign=false", *args,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, name: str, body: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"edit {name}")


def _fail_parsing(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    from code_review_graph.parser import CodeParser

    original = CodeParser.parse_bytes

    def flaky(self, path, source):
        if Path(path).name == name:
            raise RuntimeError("simulated grammar failure")
        return original(self, path, source)

    monkeypatch.setattr(CodeParser, "parse_bytes", flaky)


def _metadata(repo: Path) -> dict[str, str]:
    conn = sqlite3.connect(get_db_path(repo))
    try:
        return dict(conn.execute("SELECT key, value FROM metadata").fetchall())
    finally:
        conn.close()


def _set(repo: Path, **values: str | None) -> None:
    """Rewrite record keys the way another copy, or an older release, left them."""
    conn = sqlite3.connect(get_db_path(repo))
    try:
        for key, value in values.items():
            if value is None:
                conn.execute("DELETE FROM metadata WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)", (key, value)
                )
        conn.commit()
    finally:
        conn.close()


def _forget_record(repo: Path) -> None:
    """Leave the graph as a release from before the record would."""
    _set(repo, **{key: None for key in parser_epoch.RECORD_KEYS})


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["code-review-graph", *argv])
    try:
        cli.main()
    except SystemExit as exc:
        return int(exc.code or 0)
    return 0


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A small git repository with a graph this copy just built."""
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    monkeypatch.delenv("CRG_REPARSE_MAX_SECONDS", raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (root / "pkg").mkdir()
    (root / "pkg" / "b.py").write_text(
        "from a import a\n\n\ndef b():\n    return a()\n", encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    result = build_or_update_graph(full_rebuild=True, repo_root=str(root), postprocess="minimal")
    assert result["status"] == "ok", result
    return root


def _record(**overrides: str | None) -> dict[str, str | None]:
    record: dict[str, str | None] = {
        parser_epoch.EPOCH_KEY: str(parser_epoch.PARSER_EPOCH),
        parser_epoch.GRAMMAR_KEY: GRAMMAR,
        parser_epoch.CRG_VERSION_KEY: __version__,
        parser_epoch.SECONDS_KEY: "1.000",
        parser_epoch.FILES_KEY: "10",
        parser_epoch.PENDING_KEY: "[]",
    }
    record.update(overrides)
    return record


def _check(files: int = 10, **overrides: str | None) -> parser_epoch.ParserCheck:
    return check_parser_record(_record(**overrides).get, lambda: files)


# ---------------------------------------------------------------------------
# Comparing a record with the running copy
# ---------------------------------------------------------------------------


def test_a_matching_record_is_current():
    check = _check()
    assert (check.state, check.action, check.message) == (CURRENT, "none", None)
    assert not check.reparse_on_update


def test_a_new_crg_version_alone_never_forces_a_rebuild():
    check = _check(**{parser_epoch.CRG_VERSION_KEY: "0.0.1"})
    assert check.state == CURRENT
    assert not check.reparse_on_update
    assert check.recorded_crg_version == "0.0.1"


def test_no_record_is_unknown_and_asks_for_build_without_rebuilding():
    check = check_parser_record({}.get, lambda: 10)
    assert (check.state, check.action) == (UNKNOWN, "build")
    assert not check.reparse_on_update
    assert "code-review-graph build" in (check.message or "")


@pytest.mark.parametrize("value", ["", "abc", "-1", "1.5"])
def test_an_unreadable_epoch_is_unknown(value):
    assert _check(**{parser_epoch.EPOCH_KEY: value}).state == UNKNOWN


def test_an_older_epoch_re_parses_on_update_when_it_is_quick(monkeypatch):
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", 2)
    check = _check(**{parser_epoch.EPOCH_KEY: "1"})
    assert (check.state, check.action, check.changed) == (OUTDATED, "update", ("epoch",))
    assert check.reparse_on_update
    assert check.fix_command == "code-review-graph update"
    assert "parser epoch 1; this copy: parser epoch 2" in (check.message or "")


def test_other_grammars_re_parse_on_update():
    check = _check(**{parser_epoch.GRAMMAR_KEY: "0.0.1"})
    assert (check.state, check.changed) == (OUTDATED, ("grammar",))
    assert check.reparse_on_update


def test_a_record_without_grammars_re_parses_once():
    check = _check(**{parser_epoch.GRAMMAR_KEY: ""})
    assert check.state == OUTDATED
    assert check.reparse_on_update


def test_grammars_this_copy_cannot_read_are_not_a_reason_to_rebuild(monkeypatch):
    monkeypatch.setattr(parser_epoch, "running_grammar_version", lambda: None)
    assert _check().state == CURRENT


def test_an_outdated_graph_that_would_be_slow_asks_for_build():
    check = _check(**{parser_epoch.GRAMMAR_KEY: "0.0.1", parser_epoch.SECONDS_KEY: "120"})
    assert (check.state, check.action) == (OUTDATED, "build")
    assert not check.reparse_on_update
    assert check.fix_command == "code-review-graph build"
    assert "about 120 s" in (check.message or "")
    assert "code-review-graph build" in (check.message or "")


def test_the_last_build_time_grows_with_the_graph():
    """A graph that grew 100-fold since its last full build takes far longer."""
    small = _check(files=10, **{parser_epoch.GRAMMAR_KEY: "0.0.1"})
    grown = _check(files=1000, **{parser_epoch.GRAMMAR_KEY: "0.0.1"})
    assert small.reparse_on_update
    assert grown.estimated_seconds == pytest.approx(100.0)
    assert not grown.reparse_on_update


def test_no_build_time_means_no_automatic_re_parse():
    check = _check(**{parser_epoch.GRAMMAR_KEY: "0.0.1", parser_epoch.SECONDS_KEY: None})
    assert (check.state, check.action) == (OUTDATED, "build")
    assert "does not say how long" in (check.message or "")


@pytest.mark.parametrize(("value", "allowed"), [("0", False), ("200", True), ("0.5", False)])
def test_the_limit_comes_from_the_environment(monkeypatch, value, allowed):
    monkeypatch.setenv("CRG_REPARSE_MAX_SECONDS", value)
    check = _check(**{parser_epoch.GRAMMAR_KEY: "0.0.1"})
    assert check.reparse_on_update is allowed


def test_an_invalid_limit_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("CRG_REPARSE_MAX_SECONDS", "soon")
    assert parser_epoch.reparse_max_seconds() == parser_epoch.DEFAULT_REPARSE_MAX_SECONDS


def test_a_graph_with_forgotten_files_is_left_to_build():
    """A full build brings back files ``forget`` dropped, so update never starts one."""
    check = _check(**{parser_epoch.GRAMMAR_KEY: "0.0.1", parser_epoch.FORGOTTEN_KEY: "1"})
    assert (check.state, check.action) == (OUTDATED, "build")
    assert not check.reparse_on_update
    assert "'forget'" in (check.message or "")
    assert _check(**{parser_epoch.GRAMMAR_KEY: "0.0.1", parser_epoch.FORGOTTEN_KEY: "0"}) \
        .reparse_on_update


def test_a_record_from_a_newer_copy_is_left_alone(monkeypatch):
    check = _check(**{parser_epoch.EPOCH_KEY: str(parser_epoch.PARSER_EPOCH + 1)})
    assert (check.state, check.action) == (NEWER, "upgrade")
    assert not check.reparse_on_update
    assert check.fix_command is None
    assert "Upgrade this copy" in (check.message or "")
    assert _check(**{parser_epoch.GRAMMAR_KEY: "999.0"}).state == NEWER


_COPIES = [
    (epoch, grammar)
    for epoch in (1, 2, 3)
    for grammar in ("0.12.0", "0.13", "0.13.0", "0.13.0rc1", "0.13.0.post1", "1.0", None)
]


@pytest.mark.parametrize("writer", _COPIES)
def test_two_copies_never_both_re_parse(monkeypatch, writer):
    """Whatever two copies hold, at most one of them sees the other's record as
    older; otherwise each would re-parse every file after the other's update."""
    def sees_outdated(reader: tuple[int, str | None], record: tuple[int, str | None]) -> bool:
        monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", reader[0])
        monkeypatch.setattr(parser_epoch, "running_grammar_version", lambda: reader[1])
        return _check(**{
            parser_epoch.EPOCH_KEY: str(record[0]),
            parser_epoch.GRAMMAR_KEY: record[1] or "",
        }).state == OUTDATED

    for reader in _COPIES:
        assert not (sees_outdated(reader, writer) and sees_outdated(writer, reader)), (
            reader, writer,
        )


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("0.12.0", "0.13.0"),
        ("0.9", "0.13"),
        ("0.13.0rc1", "0.13.0"),
        ("0.13.0", "0.13.0.post1"),
        ("1.0.dev1", "1.0"),
    ],
)
def test_grammar_versions_are_ordered(older, newer):
    assert parser_epoch._compare_grammar(older, newer) == -1
    assert parser_epoch._compare_grammar(newer, older) == 1


def test_a_trailing_zero_is_the_same_grammar_version():
    assert parser_epoch._compare_grammar("0.13", "0.13.0") == 0


def test_stored_text_is_made_safe_and_short():
    check = _check(**{parser_epoch.CRG_VERSION_KEY: "2.4\x00\x1b[31m" + "9" * 500})
    shown = check.recorded_crg_version or ""
    assert "\x00" not in shown and "\x1b" not in shown
    assert len(shown) <= 64


def test_only_safe_relative_paths_stay_pending():
    pending = json.dumps(["ok.py", "pkg/x.py", "/etc/passwd", "../up.py", "", 7, "pkg/../y.py"])
    check = _check(**{parser_epoch.PENDING_KEY: pending})
    assert check.pending_files == ("ok.py", "pkg/x.py")
    assert check.state == CURRENT
    assert check.fix_command == "code-review-graph update"
    assert "2 file(s) hold rows another parser wrote" in (check.message or "")
    assert _check(**{parser_epoch.PENDING_KEY: "{not json"}).pending_files == ()


def test_the_json_shape():
    data = _check(**{parser_epoch.GRAMMAR_KEY: "0.0.1"}).to_json()
    assert set(data) == {
        "state", "action", "changed", "recorded", "running", "pending_files",
        "estimated_reparse_seconds", "message",
    }
    assert data["recorded"] == {
        "epoch": parser_epoch.PARSER_EPOCH, "grammar_version": "0.0.1",
        "crg_version": __version__,
    }
    assert data["running"] == {
        "epoch": parser_epoch.PARSER_EPOCH, "grammar_version": GRAMMAR,
        "crg_version": __version__,
    }
    assert (data["state"], data["action"], data["changed"]) == ("outdated", "update", ["grammar"])
    assert data["pending_files"] == 0
    assert data["estimated_reparse_seconds"] == 1.0
    assert isinstance(data["message"], str)
    json.dumps(data)


# ---------------------------------------------------------------------------
# What a build records
# ---------------------------------------------------------------------------


def test_a_full_build_records_the_parser(repo):
    meta = _metadata(repo)
    assert meta[parser_epoch.EPOCH_KEY] == str(parser_epoch.PARSER_EPOCH)
    assert meta[parser_epoch.GRAMMAR_KEY] == GRAMMAR
    assert meta[parser_epoch.CRG_VERSION_KEY] == __version__
    assert float(meta[parser_epoch.SECONDS_KEY]) >= 0
    assert meta[parser_epoch.FILES_KEY] == "2"
    assert json.loads(meta[parser_epoch.PENDING_KEY]) == []


def test_the_record_lives_in_the_existing_metadata_table(repo):
    """No new table and no schema change: the record is six metadata rows."""
    from code_review_graph.migrations import LATEST_VERSION

    conn = sqlite3.connect(get_db_path(repo))
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        schema = conn.execute(
            "SELECT value FROM metadata WHERE key = 'schema_version'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert not any("parser" in name for name in tables)
    assert int(schema) == LATEST_VERSION


def test_set_metadata_many_writes_every_key(tmp_path):
    with GraphStore(tmp_path / "graph.db") as store:
        store.set_metadata_many({"one": "1", "two": "2"})
        assert (store.get_metadata("one"), store.get_metadata("two")) == ("1", "2")
        # Inside an open transaction it joins it rather than nesting.
        store._conn.execute("BEGIN IMMEDIATE")
        store.set_metadata_many({"one": "3"})
        assert not store._conn.in_transaction
        assert store.get_metadata("one") == "3"


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def test_update_on_a_current_graph_stays_incremental(repo):
    _commit(repo, "c.py", "def c():\n    return 3\n")
    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert result["build_type"] == "incremental"
    assert result["changed_files"] == ["c.py"]
    assert result["parser"]["state"] == "current"
    assert "warnings" not in result


def test_a_new_crg_version_alone_keeps_update_incremental(repo):
    _set(repo, **{parser_epoch.CRG_VERSION_KEY: "0.0.1"})
    _commit(repo, "c.py", "def c():\n    return 3\n")
    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert result["build_type"] == "incremental"
    assert result["files_updated"] == 1
    assert result["parser"]["state"] == "current"
    # The record names the copy that last parsed every file, so it stays.
    assert _metadata(repo)[parser_epoch.CRG_VERSION_KEY] == "0.0.1"


def test_a_new_epoch_re_parses_every_file_once(repo, monkeypatch):
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
    _commit(repo, "c.py", "def c():\n    return 3\n")

    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="minimal")

    assert result["status"] == "ok", result
    assert result["build_type"] == "full"
    assert result["recovery_reason"] == "parser_changed"
    assert result["files_parsed"] == 3
    assert result["summary"].startswith("The parser changed since the last full build")
    assert result["parser"]["state"] == "current"
    assert result["parser"]["recorded"]["epoch"] == parser_epoch.PARSER_EPOCH
    assert _metadata(repo)[parser_epoch.EPOCH_KEY] == str(parser_epoch.PARSER_EPOCH)

    # Once: the next update is incremental again.
    again = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert again["build_type"] == "incremental"


def test_new_grammars_re_parse_every_file_once(repo, monkeypatch):
    monkeypatch.setattr(parser_epoch, "running_grammar_version", lambda: "999.0.0")
    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert (result["build_type"], result["recovery_reason"]) == ("full", "parser_changed")
    assert _metadata(repo)[parser_epoch.GRAMMAR_KEY] == "999.0.0"


def test_a_re_parse_keeps_what_fails_and_retries_it(repo, monkeypatch):
    """A file the new parser cannot read keeps its rows, goes on the pending
    list, and the next update tries it again whatever its hash says."""
    with GraphStore(get_db_path(repo)) as store:
        before = {n.qualified_name for n in store.get_nodes_by_file(str(repo / "pkg" / "b.py"))}
    assert before

    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
    _fail_parsing(monkeypatch, "b.py")
    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert result["recovery_reason"] == "parser_changed"
    assert [e["file"] for e in result["errors"]] == ["pkg/b.py"]
    with GraphStore(get_db_path(repo)) as store:
        kept = {n.qualified_name for n in store.get_nodes_by_file(str(repo / "pkg" / "b.py"))}
    assert kept == before
    assert json.loads(_metadata(repo)[parser_epoch.PENDING_KEY]) == ["pkg/b.py"]
    assert result["parser"]["pending_files"] == 1
    assert any("hold rows another parser wrote" in w for w in result["warnings"])

    # Still failing: it stays pending, and the update stays incremental.
    retried = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert retried["build_type"] == "incremental"
    assert "pkg/b.py" in retried["changed_files"]
    assert json.loads(_metadata(repo)[parser_epoch.PENDING_KEY]) == ["pkg/b.py"]

    # Parses again: off the list, with no change to the file itself.
    monkeypatch.undo()
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
    fixed = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert fixed["build_type"] == "incremental"
    assert fixed["files_updated"] == 1
    assert json.loads(_metadata(repo)[parser_epoch.PENDING_KEY]) == []
    assert fixed["parser"]["pending_files"] == 0


def test_a_slow_re_parse_is_left_to_build(repo, monkeypatch, capsys):
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
    _set(repo, **{parser_epoch.SECONDS_KEY: "600"})
    _commit(repo, "c.py", "def c():\n    return 3\n")

    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert result["build_type"] == "incremental"
    assert result["changed_files"] == ["c.py"]
    assert result["parser"]["state"] == "outdated"
    assert result["parser"]["action"] == "build"
    [warning] = result["warnings"]
    # 600 s for two files, and the graph holds three now.
    assert "about 900 s" in warning and "Run 'code-review-graph build'" in warning

    # The CLI says so on stderr, and quiet runs (the hooks) say nothing.
    _commit(repo, "d.py", "def d():\n    return 4\n")
    assert _cli(monkeypatch, "update", "--repo", str(repo), "--skip-postprocess") == 0
    err = capsys.readouterr().err
    assert "Warning: The parser changed since the graph was built" in err
    _commit(repo, "e.py", "def e():\n    return 5\n")
    assert _cli(monkeypatch, "update", "--repo", str(repo), "--quiet") == 0
    assert "parser" not in capsys.readouterr().err.lower()

    # build re-parses and records it.
    rebuilt = build_or_update_graph(full_rebuild=True, repo_root=str(repo), postprocess="none")
    assert rebuilt["parser"]["state"] == "current"
    assert "warnings" not in rebuilt


def test_update_does_not_bring_back_forgotten_files(repo, monkeypatch, capsys):
    assert _cli(monkeypatch, "forget", "pkg/b.py", "--repo", str(repo)) == 0
    capsys.readouterr()
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)

    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")

    assert result["build_type"] == "incremental"
    assert result["parser"]["action"] == "build"
    assert any("'forget'" in w for w in result["warnings"])
    with GraphStore(get_db_path(repo)) as store:
        assert not store.get_nodes_by_file(str(repo / "pkg" / "b.py"))


def test_a_graph_from_a_newer_copy_is_not_re_parsed(repo):
    newer = str(parser_epoch.PARSER_EPOCH + 1)
    _set(repo, **{parser_epoch.EPOCH_KEY: newer})
    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert result["build_type"] == "incremental"
    assert result["parser"]["state"] == "newer"
    assert any("newer copy" in w for w in result["warnings"])
    assert _metadata(repo)[parser_epoch.EPOCH_KEY] == newer


def test_rows_an_older_copy_writes_are_parsed_again_by_the_recorded_one(repo, monkeypatch):
    """An older watcher still running next to a newer copy: the files it
    updates go on the pending list, and the newer copy parses them again."""
    recorded = parser_epoch.PARSER_EPOCH
    with monkeypatch.context() as older:
        older.setattr(parser_epoch, "PARSER_EPOCH", recorded - 1)
        _commit(repo, "a.py", "def a():\n    return 10\n")
        stale = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
        assert stale["parser"]["state"] == "newer"
    # pkg/b.py imports a.py, so its edges were parsed again too.
    assert json.loads(_metadata(repo)[parser_epoch.PENDING_KEY]) == ["a.py", "pkg/b.py"]
    assert _metadata(repo)[parser_epoch.EPOCH_KEY] == str(recorded)

    healed = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert healed["build_type"] == "incremental"
    assert "a.py" in healed["changed_files"]
    assert healed["files_updated"] >= 1
    assert json.loads(_metadata(repo)[parser_epoch.PENDING_KEY]) == []
    assert "warnings" not in healed


def test_rows_a_newer_copy_writes_into_an_old_record_are_parsed_again(repo, monkeypatch):
    """A newer copy that leaves the re-parse to ``build`` lists what it stores,
    so the copy the record names keeps its rows its own until then."""
    _set(repo, **{parser_epoch.SECONDS_KEY: "600"})
    with monkeypatch.context() as newer:
        newer.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
        _commit(repo, "c.py", "def c():\n    return 3\n")
        build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert json.loads(_metadata(repo)[parser_epoch.PENDING_KEY]) == ["c.py"]

    healed = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert "c.py" in healed["changed_files"]
    assert json.loads(_metadata(repo)[parser_epoch.PENDING_KEY]) == []


def test_watch_and_other_direct_callers_re_parse_too(repo, monkeypatch):
    """The watcher calls incremental_update itself, not build_or_update_graph."""
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
    with GraphStore(get_db_path(repo)) as store:
        result = incremental_update(repo, store, changed_files=[])
    assert result["parser_reparse"] is True
    assert result["files_updated"] == 2
    assert _metadata(repo)[parser_epoch.EPOCH_KEY] == str(parser_epoch.PARSER_EPOCH)


# ---------------------------------------------------------------------------
# A graph an older release built (no record)
# ---------------------------------------------------------------------------


def test_an_older_graph_is_warned_about_and_never_rebuilt_by_update(repo, monkeypatch, capsys):
    _forget_record(repo)
    _commit(repo, "c.py", "def c():\n    return 3\n")

    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert result["build_type"] == "incremental"
    assert result["changed_files"] == ["c.py"]
    assert result["parser"]["state"] == "unknown"
    assert any("Run 'code-review-graph build'" in w for w in result["warnings"])
    # update must not claim a record for rows it did not re-parse.
    assert parser_epoch.EPOCH_KEY not in _metadata(repo)

    assert _cli(monkeypatch, "status", "--repo", str(repo)) == 0
    out = capsys.readouterr().out
    assert "Parser: UNKNOWN - The graph does not record which parser built it" in out

    assert _cli(monkeypatch, "status", "--repo", str(repo), "--json") == 0
    status = json.loads(capsys.readouterr().out)
    assert status["parser"]["state"] == "unknown"
    assert status["parser"]["recorded"] == {
        "epoch": None, "grammar_version": None, "crg_version": None,
    }

    report_info, findings = doctor.check_graph(repo)
    [finding] = [f for f in findings if "does not record which parser" in f.message]
    assert (finding.status, finding.fix) == (doctor.WARN, "Run: code-review-graph build")
    assert report_info["parser"]["state"] == "unknown"

    # build records it, and everything reads current again.
    build_or_update_graph(full_rebuild=True, repo_root=str(repo), postprocess="none")
    assert _metadata(repo)[parser_epoch.EPOCH_KEY] == str(parser_epoch.PARSER_EPOCH)
    assert _cli(monkeypatch, "status", "--repo", str(repo)) == 0
    assert "Parser:" not in capsys.readouterr().out


def test_an_older_schema_graph_is_unknown_after_its_migration(tmp_path):
    """A graph from before the record, at an older schema, migrates and reads
    as unknown; the migration adds no parser rows of its own."""
    from code_review_graph.migrations import LATEST_VERSION

    db = tmp_path / "graph.db"
    with GraphStore(db) as store:
        store.set_metadata("schema_version", str(LATEST_VERSION - 1))
    with GraphStore(db) as store:
        assert int(store.get_metadata("schema_version") or 0) == LATEST_VERSION
        assert parser_epoch.check_store(store).state == UNKNOWN


# ---------------------------------------------------------------------------
# status, doctor and the MCP stats tool
# ---------------------------------------------------------------------------


def test_status_is_quiet_about_a_current_parser(repo, monkeypatch, capsys):
    assert _cli(monkeypatch, "status", "--repo", str(repo)) == 0
    assert "Parser:" not in capsys.readouterr().out
    assert _cli(monkeypatch, "status", "--repo", str(repo), "--json") == 0
    parser = json.loads(capsys.readouterr().out)["parser"]
    assert (parser["state"], parser["action"], parser["message"]) == ("current", "none", None)
    assert parser["recorded"] == parser["running"] == {
        "epoch": parser_epoch.PARSER_EPOCH, "grammar_version": GRAMMAR,
        "crg_version": __version__,
    }


def test_status_names_an_outdated_parser(repo, monkeypatch, capsys):
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
    assert _cli(monkeypatch, "status", "--repo", str(repo)) == 0
    out = capsys.readouterr().out
    assert "Parser: OUTDATED - The parser changed since the graph was built" in out
    assert "The next 'code-review-graph update' re-parses every file once." in out


def test_doctor_reports_a_current_parser(repo):
    info, findings = doctor.check_graph(repo)
    [finding] = [f for f in findings if f.message.startswith("Parser:")]
    assert finding.status == doctor.OK
    assert f"parser epoch {parser_epoch.PARSER_EPOCH}" in finding.message
    assert f"tree-sitter-language-pack {GRAMMAR}" in finding.message
    assert f"built by code-review-graph {__version__}" in finding.message
    assert info["parser"]["state"] == "current"


def test_doctor_warns_about_an_outdated_parser_and_names_update(repo, monkeypatch):
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
    info, findings = doctor.check_graph(repo)
    [finding] = [f for f in findings if "parser changed" in f.message]
    assert finding.status == doctor.WARN
    assert finding.fix == "Run: code-review-graph update"
    assert "re-parses every file once" in finding.message
    assert info["parser"]["action"] == "update"


def test_doctor_warns_about_a_slow_re_parse_and_names_build(repo, monkeypatch):
    monkeypatch.setattr(parser_epoch, "PARSER_EPOCH", parser_epoch.PARSER_EPOCH + 1)
    _set(repo, **{parser_epoch.SECONDS_KEY: "600"})
    _, findings = doctor.check_graph(repo)
    [finding] = [f for f in findings if "parser changed" in f.message]
    assert finding.fix == "Run: code-review-graph build"
    assert "about 600 s" in finding.message


def test_doctor_warns_about_a_newer_copy_and_names_the_upgrade(repo):
    _set(repo, **{parser_epoch.EPOCH_KEY: str(parser_epoch.PARSER_EPOCH + 1)})
    _, findings = doctor.check_graph(repo)
    [finding] = [f for f in findings if "newer copy" in f.message]
    assert finding.status == doctor.WARN
    assert finding.fix.startswith("Upgrade this copy")


def test_doctor_json_carries_the_parser_and_stays_read_only(repo):
    db = get_db_path(repo)
    before = db.stat().st_mtime_ns
    report = doctor.diagnose(repo, run=lambda argv, cwd: None)
    data = report.to_json()
    assert data["graph"]["parser"]["state"] == "current"
    assert [c["status"] for c in data["checks"] if c["message"].startswith("Parser:")] == ["ok"]
    assert db.stat().st_mtime_ns == before


def test_the_mcp_stats_tool_reports_the_parser(repo):
    stats = list_graph_stats(repo_root=str(repo))
    assert stats["parser"]["state"] == "current"
    assert f"Parser: parser epoch {parser_epoch.PARSER_EPOCH}" in stats["summary"]

    _forget_record(repo)
    stats = list_graph_stats(repo_root=str(repo))
    assert stats["parser"]["state"] == "unknown"
    assert "Parser: unknown - The graph does not record" in stats["summary"]


def test_the_mcp_build_tool_reports_the_parser(repo):
    result = build_or_update_graph(full_rebuild=False, repo_root=str(repo), postprocess="none")
    assert result["parser"]["state"] == "current"
    full = build_or_update_graph(full_rebuild=True, repo_root=str(repo), postprocess="none")
    assert full["parser"]["recorded"]["epoch"] == parser_epoch.PARSER_EPOCH


def test_full_build_called_directly_records_the_parser(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    root = tmp_path / "plain"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "x.py").write_text("def x():\n    return 0\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    with GraphStore(get_db_path(root)) as store:
        full_build(root, store)
        assert parser_epoch.check_store(store).state == CURRENT
