"""A file put back unchanged after an update dropped it returns to the graph (#1371)."""

import json
import subprocess

import pytest

from code_review_graph import incremental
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


def _kept_out(store):
    return json.loads(store.get_metadata("removed_files_kept_out") or "[]")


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


def _count_listed_work(store, monkeypatch, listed):
    """Collect every *listed* path that is looked up in the graph or checked on disk."""
    touched = []
    lookup, keep = store.get_nodes_by_file, incremental._keep_candidate

    def counted_lookup(path):
        touched.extend(name for name in listed if str(path).endswith(f"/{name}"))
        return lookup(path)

    def counted_keep(root, rel_path, *args, **kwargs):
        touched.extend({rel_path} & listed)
        return keep(root, rel_path, *args, **kwargs)

    monkeypatch.setattr(store, "get_nodes_by_file", counted_lookup)
    monkeypatch.setattr(incremental, "_keep_candidate", counted_keep)
    return touched


def test_long_list_costs_later_updates_nothing(repo, store, monkeypatch):
    """A big folder an ignore rule keeps out must not slow every later update."""
    names = {f"third_party/m{number}.py" for number in range(60)}
    (repo / "third_party").mkdir()
    for name in names:
        (repo / name).write_text("def f():\n    return 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "vendor")
    _update(repo, store)
    ignore = repo / ".code-review-graphignore"
    ignore.write_text("third_party/**\n")
    _update(repo, store)
    assert _files(repo, store) == {"main.py", "util.py"}

    # Still on the list a watch batch reads, as no plain update ran since.
    touched = _count_listed_work(store, monkeypatch, names)
    (repo / "main.py").write_text(MAIN + "\n\nA = 1\n")
    batch = incremental_update(repo, store, changed_files=["main.py"], reconcile_stale=False)
    assert batch["files_updated"] == 1
    assert touched == []

    _update(repo, store)
    touched.clear()
    (repo / "main.py").write_text(MAIN + "\n\nA = 2\n")
    assert _update(repo, store)["files_updated"] == 1
    assert touched == []

    ignore.unlink()
    _update(repo, store)
    assert _files(repo, store) == {"main.py", "util.py"} | names
    assert _recorded(store) == _kept_out(store) == []


def test_list_from_before_the_rules_were_stored(repo, store):
    """A graph with a list and no hash of the rules has every entry checked once."""
    ignore = repo / ".code-review-graphignore"
    ignore.write_text("util.py\n")
    _update(repo, store)
    assert _recorded(store) == ["util.py"]
    assert store.get_metadata("removed_files_rules") is None

    _update(repo, store)
    assert (_recorded(store), _kept_out(store)) == ([], ["util.py"])

    ignore.unlink()
    _update(repo, store)
    assert _files(repo, store) == {"main.py", "util.py"}


@pytest.mark.parametrize("marker", [None, ".svn"])
def test_list_shrinks_without_git(tmp_path, marker):
    """No diff will tell that a deletion is final, so a file still gone at the
    next update leaves the list. One back by then, or kept out by a rule, returns."""
    root = (tmp_path / "plain").resolve()
    root.mkdir()
    if marker:
        (root / marker).mkdir()
    for name in ("main.py", "util.py", "gone.py"):
        (root / name).write_text(f"def {name[:-3]}():\n    return 1\n")
    with GraphStore(get_db_path(root)) as graph:
        full_build(root, graph)
        (root / "gone.py").unlink()
        incremental_update(root, graph)
        assert _recorded(graph) == ["gone.py"]
        (root / "gone.py").write_text("def gone():\n    return 1\n")
        incremental_update(root, graph)
        assert _files(root, graph) == {"main.py", "util.py", "gone.py"}

        (root / "gone.py").unlink()
        ignore = root / ".code-review-graphignore"
        ignore.write_text("util.py\n")
        for _ in range(3):
            incremental_update(root, graph)
        assert (_recorded(graph), _kept_out(graph)) == ([], ["util.py"])

        ignore.unlink()
        incremental_update(root, graph)
        assert _files(root, graph) == {"main.py", "util.py"}


def test_file_git_leaves_out_is_not_kept_on_the_list(repo, store):
    """Git shows such a file as untracked or added once it counts again."""
    _untrack_util(repo, store, ignore=True)
    (repo / "util.py").write_text(UTIL)
    _update(repo, store)
    assert _recorded(store) == _kept_out(store) == []

    (repo / ".gitignore").write_text(".code-review-graph/\n")
    _update(repo, store)
    assert _files(repo, store) == {"main.py", "util.py"}


def test_file_returns_when_untracking_it_is_undone(repo, store):
    """Git lists no change for a file it tracks again just as its last commit has it."""
    calls = _calls(store)
    ignore = (repo / ".gitignore").read_text()
    (repo / ".gitignore").write_text(ignore + "util.py\n")
    _git(repo, "rm", "-q", "--cached", "util.py")
    _update(repo, store)
    assert "util.py" not in _files(repo, store)
    assert _recorded(store) == ["util.py"]

    (repo / ".gitignore").write_text(ignore)
    _git(repo, "reset", "-q")
    _update(repo, store)

    assert "util.py" in _files(repo, store)
    assert _calls(store) == calls
    assert _recorded(store) == []


def test_file_returns_when_its_language_does(repo, store):
    """languages.toml decides what is parsed too, so a change to it is a rule change."""
    config = repo / ".code-review-graph" / "languages.toml"
    config.write_text(
        '[languages.erlang]\nextensions = [".erl"]\ngrammar = "erlang"\n'
        'function_node_types = ["function_clause"]\n'
    )
    (repo / "tool.erl").write_text("start() -> ok.\n")
    _git(repo, "add", "tool.erl")
    _git(repo, "commit", "-qm", "erlang")
    _update(repo, store)
    assert "tool.erl" in _files(repo, store)

    text = config.read_text()
    config.unlink()
    _update(repo, store)
    _update(repo, store)
    assert "tool.erl" not in _files(repo, store)
    assert (_recorded(store), _kept_out(store)) == ([], ["tool.erl"])

    config.write_text(text)
    _update(repo, store)
    assert "tool.erl" in _files(repo, store)
