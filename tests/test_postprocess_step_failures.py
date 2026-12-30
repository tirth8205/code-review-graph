"""One failed step after a build is named, stops no other step, and can be repaired (#PRNUM).

The steps are call targets, signatures, the search index, flows and
communities. Each fails here in turn, with an SQLite error, a missing import or
a lost race for the write lock, in a build, in an update and in ``postprocess``.
The last two leave the marker that makes the next plain ``update`` do the work
again. After a repair the graph is the one a healthy build gives.
"""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from code_review_graph import communities, flows, search
from code_review_graph.errors import GraphStoreError
from code_review_graph.graph import GraphStore
from code_review_graph.pending_updates import pending_notes, record_pending_update
from code_review_graph.tools import build as build_tool
from code_review_graph.tools.build import build_or_update_graph, run_postprocess

FILES = {
    "util.py": "def helper(name):\n    return name\n\n\ndef unused():\n    return 0\n",
    "main.py": (
        "from util import helper\n\n\ndef main():\n    return step()\n\n\n"
        "def step():\n    return helper('a')\n"
    ),
    "go.mod": "module example.com/shop\n\ngo 1.22\n",
    "store/store.go": "package store\n\nfunc Load() int {\n\treturn 1\n}\n",
    # Only the call-target step can say which file ``store.Load`` is in.
    "cmd/run.go": (
        'package main\n\nimport "example.com/shop/store"\n\n'
        "func Run() int {\n\treturn store.Load()\n}\n"
    ),
}
EDITS = {
    "util.py": (
        "def helper(name, size=1):\n    return name\n\n\n"
        "def added():\n    return helper(1)\n"
    ),
    "cmd/run.go": FILES["cmd/run.go"].replace("return store", "return 2 + store"),
}


class Step(NamedTuple):
    """One step: what the warning calls it, and what it runs in each mode."""

    label: str
    owner: Any
    in_build: str
    in_update: str
    #: What a run of this step leaves behind.
    leaves: str
    #: The step imports this name when it runs, so it can be missing.
    imported: bool = True


STEPS = {
    "call targets": Step(
        "Call-target resolution", GraphStore, "resolve_bare_call_targets",
        "resolve_bare_call_targets", "calls", imported=False,
    ),
    "signatures": Step(
        "Signature computation", GraphStore, "update_node_signatures",
        "update_node_signatures", "signatures", imported=False,
    ),
    "search": Step(
        "FTS index rebuild", search, "rebuild_fts_index", "update_fts_index", "search",
    ),
    "flows": Step(
        "Flow detection", flows, "store_flows", "incremental_trace_flows", "flows",
    ),
    "communities": Step(
        "Community detection", communities, "store_communities",
        "incremental_detect_communities", "communities",
    ),
}
ALL_STEPS = pytest.mark.parametrize("step", STEPS.values(), ids=STEPS)
IMPORTED_STEPS = pytest.mark.parametrize(
    "step", [step for step in STEPS.values() if step.imported],
    ids=[name for name, step in STEPS.items() if step.imported],
)
MODES = pytest.mark.parametrize("mode", ["build", "update"])

DISK_ERROR = "disk I/O error"
LOCKED = "database is locked"


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.write(FILES)
        for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "init"]):
            subprocess.run(
                ["git", *args], cwd=root, check=True, capture_output=True,
                stdin=subprocess.DEVNULL,
            )

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")

    @property
    def db(self) -> Path:
        return self.root / ".code-review-graph" / "graph.db"

    def build(self) -> dict:
        return build_or_update_graph(full_rebuild=True, repo_root=str(self.root))

    def update(self, **options) -> dict:
        return build_or_update_graph(repo_root=str(self.root), **options)

    def postprocess(self, **options) -> dict:
        return run_postprocess(repo_root=str(self.root), **options)

    def edit(self) -> None:
        self.write(EDITS)

    def ready_for(self, mode: str) -> Callable[[], dict]:
        """Get the repository to where *mode* has work to do, and return the run."""
        if mode == "build":
            return self.build
        assert self.build()["status"] == "ok"
        self.edit()
        return self.update

    def state(self) -> str:
        with GraphStore(self.db) as store:
            return store.get_metadata("build_state")

    def derived(self) -> dict[str, Any]:
        return _derived(self.db)

    def healthy(self, monkeypatch, tmp_path: Path) -> dict[str, Any]:
        """What a build from nothing gives for the files as they are now."""
        with monkeypatch.context() as patch:
            patch.setenv("CRG_DATA_DIR", str(tmp_path / "healthy"))
            assert self.build()["status"] == "ok"
        return _derived(tmp_path / "healthy" / "graph.db")


def _derived(db: Path) -> dict[str, Any]:
    """All that the steps after a build work out, spelt without row ids."""
    with GraphStore(db) as store:
        rows = store._conn.execute
        names = {row["id"]: row["qualified_name"] for row in rows("SELECT * FROM nodes")}
        return {
            "calls": sorted(
                (row["source_qualified"], row["target_qualified"], row["target_resolution"])
                for row in rows("SELECT * FROM edges WHERE kind = 'CALLS'")
            ),
            "signatures": {
                row["qualified_name"]: row["signature"] for row in rows("SELECT * FROM nodes")
            },
            "search": {
                word: sorted(
                    names.get(row["rowid"], "a row that is gone") for row in rows(
                        "SELECT rowid FROM nodes_fts WHERE nodes_fts MATCH ?", (word,),
                    )
                )
                for word in ("helper", "main", "step", "unused", "added")
            },
            "flows": {
                names[row["entry_point_id"]]: sorted(
                    names[member["node_id"]] for member in rows(
                        "SELECT node_id FROM flow_memberships WHERE flow_id = ?", (row["id"],),
                    )
                )
                for row in rows("SELECT * FROM flows")
            },
            "communities": sorted(
                sorted(
                    names[node["id"]] for node in rows(
                        "SELECT id FROM nodes WHERE community_id = ?", (row["id"],),
                    )
                )
                for row in rows("SELECT * FROM communities")
            ),
        }


@pytest.fixture
def repo(tmp_path):
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    return Repo(root)


def _break(patch: pytest.MonkeyPatch, step: Step, mode: str, message: str) -> None:
    """Make *step* fail with an SQLite error that says *message*."""
    def fail(*args, **options):
        raise sqlite3.OperationalError(message)

    patch.setattr(step.owner, step.in_build if mode == "build" else step.in_update, fail)


def test_the_healthy_graph_has_something_in_every_part(repo, monkeypatch, tmp_path):
    """Or the comparisons below would compare nothing with nothing."""
    assert repo.build()["status"] == "ok"
    derived = repo.derived()

    root = repo.root.as_posix()
    assert (f"{root}/main.py::step", f"{root}/util.py::helper", "direct") in derived["calls"]
    assert derived["signatures"][f"{root}/util.py::helper"] == "def helper((name))"
    assert f"{root}/util.py::helper" in derived["search"]["helper"]
    assert (f"{root}/cmd/run.go::Run", f"{root}/store/store.go::Load", "direct") in (
        derived["calls"]
    )
    assert derived["flows"][f"{root}/main.py::main"] == [
        f"{root}/main.py::main", f"{root}/main.py::step", f"{root}/util.py::helper",
    ]
    assert any(f"{root}/util.py::helper" in group for group in derived["communities"])
    assert derived == repo.healthy(monkeypatch, tmp_path)


@ALL_STEPS
@MODES
def test_an_sqlite_error_is_reported_and_stops_no_other_step(
    repo, monkeypatch, tmp_path, step, mode,
):
    run = repo.ready_for(mode)
    with monkeypatch.context() as patch:
        _break(patch, step, mode, DISK_ERROR)
        result = run()

    assert result["status"] == "partial"
    assert result["build_type"] == ("full" if mode == "build" else "incremental")
    assert result["warnings"] == [f"{step.label} failed: OperationalError: {DISK_ERROR}"]
    # It would fail again each time, so it must not turn updates into rebuilds.
    assert repo.state() == "complete"

    healthy = repo.healthy(monkeypatch, tmp_path)
    broken = repo.derived()
    assert broken[step.leaves] != healthy[step.leaves]
    # A step can only use what the ones before it left.
    order = [other.leaves for other in STEPS.values()]
    after = {"calls": {"flows", "communities"}}.get(step.leaves, set())
    for part in order:
        if part != step.leaves and part not in after:
            assert broken[part] == healthy[part], part

    repaired = repo.postprocess()
    assert "warnings" not in repaired
    assert repaired["summary"] == "Post-processing complete."
    assert repo.derived() == healthy


@pytest.mark.parametrize("step", [
    pytest.param(step, id=name, marks=() if name in ("signatures", "search") else (
        pytest.mark.xfail(
            strict=True, raises=AssertionError,
            reason="after an SQLite error the next update says 'ok' and does not do the "
            "lost step again; only `postprocess` or `build` does",
        )
    ))
    for name, step in STEPS.items()
])
def test_the_next_update_repairs_a_step_lost_to_an_sqlite_error(
    repo, monkeypatch, tmp_path, step,
):
    with monkeypatch.context() as patch:
        _break(patch, step, "build", DISK_ERROR)
        assert repo.build()["status"] == "partial"
    repo.update()
    assert repo.derived() == repo.healthy(monkeypatch, tmp_path)


@ALL_STEPS
@MODES
def test_a_step_that_lost_the_write_lock_is_done_by_the_next_update(
    repo, monkeypatch, tmp_path, step, mode,
):
    run = repo.ready_for(mode)
    with monkeypatch.context() as patch:
        _break(patch, step, mode, LOCKED)
        result = run()

    assert result["postprocess_contended"] is True
    assert "postprocess_failed" not in result
    assert result["warnings"] == [f"{step.label} failed: OperationalError: {LOCKED}"]
    assert repo.state() == "postprocess-pending"
    healthy = repo.healthy(monkeypatch, tmp_path)
    assert repo.derived()[step.leaves] != healthy[step.leaves]

    # No file has changed since: the marker alone asks for the work.
    repaired = repo.update()

    assert repaired["status"] == "ok"
    assert repaired["build_type"] == "incremental"
    assert repaired["files_updated"] == 0
    assert repaired["repaired_interrupted_build"] is True
    assert repo.state() == "complete"
    assert repo.derived() == healthy


@IMPORTED_STEPS
@MODES
def test_a_missing_import_is_reported_and_stops_no_other_step(
    repo, monkeypatch, tmp_path, step, mode,
):
    run = repo.ready_for(mode)
    name = step.in_build if mode == "build" else step.in_update
    with monkeypatch.context() as patch:
        patch.delattr(step.owner, name)
        result = run()

    assert len(result["warnings"]) == 1
    assert result["warnings"][0].startswith(
        f"{step.label} failed: ImportError: cannot import name '{name}'"
    )
    assert repo.state() == "complete"
    healthy = repo.healthy(monkeypatch, tmp_path)
    broken = repo.derived()
    assert [part for part in healthy if broken[part] != healthy[part]] == [step.leaves]

    assert "warnings" not in repo.postprocess()
    assert repo.derived() == healthy


@pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="a build or update that lost a whole step to a missing import says 'ok', "
    "and only its warnings tell; an SQLite error in the same step says 'partial'",
)
@IMPORTED_STEPS
@MODES
def test_a_missing_import_makes_the_result_partial(repo, monkeypatch, step, mode):
    run = repo.ready_for(mode)
    with monkeypatch.context() as patch:
        patch.delattr(step.owner, step.in_build if mode == "build" else step.in_update)
        result = run()
    assert result["status"] == "partial"


@pytest.mark.parametrize("message", [DISK_ERROR, LOCKED])
def test_an_update_with_no_changes_reports_a_failed_step(repo, monkeypatch, message):
    """Hooks run this path after every edit; it only checks signatures and search."""
    repo.build()
    with monkeypatch.context() as patch:
        _break(patch, STEPS["search"], "update", message)
        result = repo.update()

    assert result["files_updated"] == 0
    assert result["warnings"] == [f"FTS index rebuild failed: OperationalError: {message}"]
    assert result["status"] == ("partial" if message == DISK_ERROR else "ok")
    assert repo.state() == ("complete" if message == DISK_ERROR else "postprocess-pending")

    repaired = repo.update()
    assert "warnings" not in repaired
    assert repo.state() == "complete"


@pytest.mark.parametrize("message", [DISK_ERROR, LOCKED])
def test_a_bare_update_reports_a_failed_refresh(repo, monkeypatch, message):
    """``postprocess="none"`` still settles what each edge points at."""
    repo.build()
    repo.edit()
    real = GraphStore.refresh_target_resolution
    seen: list[int] = []

    def fail_second(store):
        # The first call is the update's own, before the steps start.
        seen.append(1)
        if len(seen) == 2:
            raise sqlite3.OperationalError(message)
        return real(store)

    monkeypatch.setattr(GraphStore, "refresh_target_resolution", fail_second)
    result = repo.update(postprocess="none")

    assert result["warnings"] == [
        f"Target-resolution refresh failed: OperationalError: {message}"
    ]
    assert result["status"] == ("partial" if message == DISK_ERROR else "ok")
    assert repo.state() == "postprocess-pending"


@ALL_STEPS
@pytest.mark.parametrize("message", [DISK_ERROR, LOCKED])
def test_postprocess_names_the_failed_step_and_runs_the_others(
    repo, monkeypatch, tmp_path, step, message,
):
    """The command rebuilds everything, so it runs what a build runs."""
    repo.ready_for("update")
    assert repo.update(postprocess="none")["status"] == "ok"
    before = repo.derived()
    with monkeypatch.context() as patch:
        _break(patch, step, "build", message)
        result = repo.postprocess()

    assert result["warnings"] == [f"{step.label} failed: OperationalError: {message}"]
    assert repo.state() == ("complete" if message == DISK_ERROR else "postprocess-pending")
    healthy = repo.healthy(monkeypatch, tmp_path)
    broken = repo.derived()
    # The failed step left what it found, and wrote nothing by half.
    assert broken[step.leaves] == before[step.leaves] != healthy[step.leaves]

    assert "warnings" not in repo.postprocess()
    assert repo.state() == "complete"
    assert repo.derived() == healthy


@IMPORTED_STEPS
def test_postprocess_goes_on_past_a_missing_import(repo, monkeypatch, step):
    repo.build()
    with monkeypatch.context() as patch:
        patch.delattr(step.owner, step.in_build)
        result = repo.postprocess()
    assert len(result["warnings"]) == 1
    assert result["warnings"][0].startswith(f"{step.label} failed: ImportError")
    counts = {"search": "fts_indexed", "flows": "flows_detected",
              "communities": "communities_detected"}
    assert {key for key in counts.values() if key in result} == (
        set(counts.values()) - {counts[step.leaves]}
    )


@pytest.mark.xfail(
    strict=True, raises=AssertionError,
    reason="postprocess says 'ok' and 'Post-processing complete.' although a step failed; "
    "a build or update with the same failure says 'partial'",
)
def test_postprocess_is_partial_when_a_step_failed(repo, monkeypatch):
    repo.build()
    _break(monkeypatch, STEPS["flows"], "build", DISK_ERROR)
    result = repo.postprocess()
    assert result["status"] == "partial"


# -- the update a skipped run asked for ---------------------------------------


@pytest.mark.parametrize("failure", [
    GraphStoreError("cannot open the graph"),
    sqlite3.OperationalError(DISK_ERROR),
    OSError("no space left on device"),
], ids=["graph", "sqlite", "disk"])
def test_a_note_waits_when_the_update_it_asks_for_fails(repo, monkeypatch, caplog, failure):
    """``postprocess`` runs it once it lets go of the lock; its own work stands."""
    repo.build()
    repo.edit()
    note = record_pending_update(repo.db, ["util.py"])
    assert note is not None

    def fail(*args, **options):
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(build_tool, "build_or_update_graph", fail)
        result = repo.postprocess()

    assert result["status"] == "ok"
    assert f"Could not run the update a skipped run left a note for: {failure}" in caplog.text
    assert pending_notes(repo.db) == [note]

    # The next one runs it, and the edit is in the graph.
    repo.postprocess()
    assert pending_notes(repo.db) == []
    assert f"{repo.root.as_posix()}/util.py::added" in repo.derived()["signatures"]
