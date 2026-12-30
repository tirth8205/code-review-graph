"""A file put back unchanged after an update dropped it returns to the graph (#1371)."""

import json
import subprocess

import pytest

from code_review_graph.forget import forget_files
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import (
    _REMOVED_FILES_KEY,
    full_build,
    get_db_path,
    incremental_update,
)
from code_review_graph.postprocessing import run_post_processing

UTIL = 'def helper():\n    return "helper"\n'
MAIN = "from util import helper\n\n\ndef run():\n    return helper()\n"


def _git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.email=x@example.com", "-c", "user.name=x", *args],
        cwd=repo, check=True, capture_output=True, stdin=subprocess.DEVNULL,
    )


@pytest.fixture
def repo(tmp_path):
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    (root / "util.py").write_text(UTIL)
    (root / "main.py").write_text(MAIN)
    (root / ".gitignore").write_text(".code-review-graph/\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


@pytest.fixture
def store(repo):
    graph = GraphStore(get_db_path(repo))
    full_build(repo, graph)
    yield graph
    graph.close()


def _update(repo, store):
    """Update as the CLI does: against the commit of the last sync."""
    return incremental_update(repo, store, base=store.get_metadata("git_head_sha"))


def _files(repo, store):
    return {path.removeprefix(f"{repo.as_posix()}/") for path in store.get_all_files()}


def _calls(store):
    return sorted(
        tuple(row) for row in store._conn.execute(
            "SELECT source_qualified, target_qualified FROM edges WHERE kind = 'CALLS'"
        )
    )


def _recorded(store):
    return json.loads(store.get_metadata(_REMOVED_FILES_KEY) or "[]")


def test_restored_file_and_its_callers_return(repo, store):
    built = _calls(store)
    assert any(target.endswith("util.py::helper") for _source, target in built)

    (repo / "util.py").unlink()
    _update(repo, store)
    # Still deleted at a second update: it must not be forgotten about.
    _update(repo, store)
    assert _files(repo, store) == {"main.py"}

    _git(repo, "checkout", "-q", "--", "util.py")
    result = _update(repo, store)
    run_post_processing(store)

    assert "util.py" in result["changed_files"]
    assert _files(repo, store) == {"main.py", "util.py"}
    assert _calls(store) == built
    assert _recorded(store) == []
    assert _update(repo, store)["files_updated"] == 0


def test_file_returns_when_its_ignore_rule_goes(repo, store):
    ignore = repo / ".code-review-graphignore"
    ignore.write_text("util.py\n")
    _update(repo, store)
    _update(repo, store)
    assert _files(repo, store) == {"main.py"}

    ignore.unlink()
    _update(repo, store)
    assert _files(repo, store) == {"main.py", "util.py"}


def _untrack_util(repo, store, ignore=False):
    """Take util.py out of Git and update, so the graph drops and records it."""
    _git(repo, "rm", "-q", "util.py")
    if ignore:
        with open(repo / ".gitignore", "a") as fh:
            fh.write("util.py\n")
        _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-qm", "untrack util")
    _update(repo, store)
    assert _files(repo, store) == {"main.py"}
    assert _recorded(store) == ["util.py"]


def test_file_back_but_ignored_by_git_stays_out(repo, store):
    """A full build leaves out a file Git ignores, so an update must too."""
    _untrack_util(repo, store, ignore=True)
    (repo / "util.py").write_text(UTIL)

    _update(repo, store)
    _update(repo, store)
    assert _files(repo, store) == {"main.py"}

    full_build(repo, store)
    assert _files(repo, store) == {"main.py"}


def test_file_back_from_install_stays_out(repo, store):
    """A full build leaves out an untracked file install wrote, so an update must too."""
    _untrack_util(repo, store)
    (repo / "util.py").write_text(UTIL)
    (repo / ".code-review-graph" / "install-manifest.json").write_text(
        json.dumps({"version": 1, "files": ["util.py"]})
    )

    _update(repo, store)
    _update(repo, store)
    assert _files(repo, store) == {"main.py"}

    full_build(repo, store)
    assert _files(repo, store) == {"main.py"}


def test_committed_deletion_leaves_the_record(repo, store):
    (repo / "util.py").unlink()
    _update(repo, store)
    assert _recorded(store) == ["util.py"]

    _git(repo, "commit", "-qam", "drop util")
    _update(repo, store)
    _update(repo, store)
    assert _recorded(store) == []

    # From here the diff itself shows the file coming back.
    _git(repo, "revert", "--no-edit", "HEAD")
    _update(repo, store)
    assert _files(repo, store) == {"main.py", "util.py"}


def test_forgotten_file_stays_out(repo, store):
    forget_files(store, repo, [(repo / "util.py").as_posix()])
    (repo / "util.py").unlink()
    _update(repo, store)
    _git(repo, "checkout", "-q", "--", "util.py")
    _update(repo, store)
    assert _files(repo, store) == {"main.py"}


def test_full_build_clears_the_record(repo, store):
    (repo / "util.py").unlink()
    _update(repo, store)
    full_build(repo, store)
    assert _recorded(store) == []


def test_watch_batch_records_without_reading_the_whole_graph(repo, store, monkeypatch):
    """Watch batches stay in step with their events, so only the paths in
    question are looked up, never every file in the graph."""
    def whole_graph():
        raise AssertionError("read every file in the graph")

    monkeypatch.setattr(store, "get_all_files", whole_graph)
    (repo / "util.py").unlink()
    incremental_update(repo, store, changed_files=["util.py"], reconcile_stale=False)
    assert _recorded(store) == ["util.py"]

    (repo / "util.py").write_text(UTIL)
    incremental_update(repo, store, changed_files=["util.py"], reconcile_stale=False)
    assert _recorded(store) == []
    monkeypatch.undo()
    assert _files(repo, store) == {"main.py", "util.py"}
