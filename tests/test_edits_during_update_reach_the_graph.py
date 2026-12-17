"""An edit saved while another write holds the lock still reaches the graph.

A hook or watch batch that finds the write lock held stands down. The running
update may already have read the edited file, so the run that stands down
leaves a pending-update note in the data directory, and the lock holder runs
one more incremental pass for the notes before it lets go. These tests pin:

* an edit made during a held lock reaches the graph;
* several skipped hooks merge into one extra pass;
* the extra passes stop at a bound and leave the rest for the next update;
* a note left by a killed process is picked up by the next update;
* a note that lands while the holder is letting go is not stranded;
* the watcher leaves notes and reads them, and writers that are not updates
  (``postprocess``, ``embed``, ``forget``) run the update they held up;
* Windows file behaviour: no ``flock`` there, and a file another process has
  open cannot be deleted.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from code_review_graph import cli, hook_update, incremental, locking, pending_updates
from code_review_graph.graph import GraphStore
from code_review_graph.locking import WriteLock
from code_review_graph.pending_updates import (
    PendingBatch,
    PendingDrain,
    clear_pending_notes,
    has_pending_updates,
    is_pending_note,
    list_pending_notes,
    read_pending_updates,
    record_pending_update,
    relative_files,
)
from code_review_graph.tools import build as build_module
from code_review_graph.tools import docs as docs_module
from code_review_graph.tools.build import build_or_update_graph, run_postprocess

flock_only = pytest.mark.skipif(
    sys.platform == "win32", reason="the write lock is flock, which Windows does not have",
)

_BOUND = 15.0
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "CRG Test",
    "GIT_AUTHOR_EMAIL": "crg-tests@example.invalid",
    "GIT_COMMITTER_NAME": "CRG Test",
    "GIT_COMMITTER_EMAIL": "crg-tests@example.invalid",
}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True,
        env={**os.environ, **_GIT_ENV},
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A committed repository with a complete graph of three files."""
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.setattr(incremental, "_DEBOUNCE_SECONDS", 0.05)
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("alpha", "beta", "gamma"):
        (root / f"{name}.py").write_text(
            f"def {name}Helper():\n    return 1\n", encoding="utf-8",
        )
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    root = root.resolve()
    built = build_or_update_graph(full_rebuild=True, repo_root=str(root), postprocess="none")
    assert built["status"] == "ok", built
    return root


def _db(repo: Path) -> Path:
    return incremental.get_db_path(repo, read_only=True)


def _names(repo: Path, name: str) -> set[str]:
    with GraphStore(_db(repo)) as store:
        return {node.name for node in store.get_nodes_by_file(str(repo / name))}


def _edit(repo: Path, name: str, function: str) -> Path:
    path = repo / name
    stem = Path(name).stem
    path.write_text(
        f"def {stem}Helper():\n    return 1\n\ndef {function}():\n    return 2\n",
        encoding="utf-8",
    )
    return path


def _notes(repo: Path) -> list[Path]:
    return list_pending_notes(_db(repo))


def _hook(repo: Path, path: Path) -> dict:
    """What the edit hook does, with the result kept for the test to read."""
    return build_or_update_graph(
        full_rebuild=False, repo_root=str(repo), postprocess="minimal",
        edited_files=[str(path)],
    )


class _CountingUpdate:
    """Wraps ``incremental_update`` in the build tool and counts the passes.

    *during* runs after the real update returned, with the write lock still
    held: what a user saving a file while the update finishes looks like.
    """

    def __init__(self, monkeypatch, during=None) -> None:
        self.calls: list[list[str] | None] = []
        self.during = during
        self._real = build_module.incremental_update
        monkeypatch.setattr(build_module, "incremental_update", self)

    def __call__(self, *args, **kwargs):
        result = self._real(*args, **kwargs)
        self.calls.append(kwargs.get("changed_files"))
        if self.during is not None:
            self.during(len(self.calls))
        return result


# --- the notes themselves -----------------------------------------------------


def test_a_note_names_the_files_it_was_given(tmp_path):
    db = tmp_path / "data" / "graph.db"
    note = record_pending_update(db, ["src/a.py", "b.py"])

    assert note is not None and note.parent == db.parent and is_pending_note(note)
    batch = read_pending_updates(db)
    assert batch == PendingBatch(notes=(note,), rescan=False, files=("src/a.py", "b.py"))


def test_a_note_without_files_asks_for_a_rescan(tmp_path):
    db = tmp_path / "graph.db"
    record_pending_update(db, None)

    batch = read_pending_updates(db)
    assert batch is not None and batch.rescan and batch.files == ()


def test_several_notes_merge_into_one_batch(tmp_path):
    db = tmp_path / "graph.db"
    first = record_pending_update(db, ["a.py", "b.py"])
    second = record_pending_update(db, ["b.py", "c.py"])
    third = record_pending_update(db, ["a.py"])

    batch = read_pending_updates(db)
    assert batch is not None
    assert set(batch.notes) == {first, second, third}
    assert not batch.rescan
    assert sorted(batch.files) == ["a.py", "b.py", "c.py"]

    record_pending_update(db, None)
    merged = read_pending_updates(db)
    assert merged is not None and merged.rescan and merged.files == ()


def test_every_note_gets_its_own_file(tmp_path):
    """No two writers share a file, so writing one needs no lock of its own."""
    db = tmp_path / "graph.db"
    notes = {record_pending_update(db, ["a.py"]) for _ in range(20)}
    assert len(notes) == 20


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b'{"version":1,"rescan":false,"files":["a.p', id="cut-short"),
        pytest.param(b"\xff\xfe\x00garbage", id="not-text"),
        pytest.param(b"[1, 2, 3]", id="not-an-object"),
        pytest.param(
            json.dumps({"rescan": False, "files": "a.py"}).encode(), id="files-not-a-list",
        ),
        pytest.param(json.dumps({"rescan": False, "files": []}).encode(), id="no-files"),
        pytest.param(json.dumps({"rescan": False, "files": ["../out.py"]}).encode(), id="dot-dot"),
        pytest.param(json.dumps({"rescan": False, "files": ["/etc/x.py"]}).encode(), id="absolute"),
        pytest.param(json.dumps({"rescan": False, "files": ["C:\\x.py"]}).encode(), id="drive"),
        pytest.param(json.dumps({"rescan": False, "files": ["a\x00.py"]}).encode(), id="nul"),
        pytest.param(json.dumps({"files": ["a.py"]}).encode(), id="no-rescan-flag"),
        pytest.param(b" " * ((1 << 20) + 1), id="too-large"),
    ],
)
def test_a_note_that_cannot_be_trusted_asks_for_a_rescan(tmp_path, content):
    """A note cut short by a crash, or not written by this module, asks for
    the widest pass rather than none."""
    db = tmp_path / "graph.db"
    (tmp_path / "pending-update.1.bad.json").write_bytes(content)

    batch = read_pending_updates(db)
    assert batch is not None and batch.rescan


def test_other_files_in_the_data_directory_are_not_notes(tmp_path):
    db = tmp_path / "graph.db"
    others = ("graph.db", "write.lock", "pending-update.json.tmp", "pending-update", ".gitignore")
    for name in others:
        (tmp_path / name).write_text("x", encoding="utf-8")
    assert read_pending_updates(db) is None
    assert not has_pending_updates(db)


def test_things_named_like_notes_that_are_not_files_are_ignored(tmp_path):
    """They could never be read or deleted, so a holder would look for ever."""
    db = tmp_path / "graph.db"
    (tmp_path / "pending-update.1.folder.json").mkdir()
    if sys.platform != "win32":
        (tmp_path / "pending-update.2.link.json").symlink_to(tmp_path / "missing")
    assert read_pending_updates(db) is None

    drain = PendingDrain(db)
    drain.after_release(_AlwaysFree(), lambda _batch: pytest.fail("ran a pass for nothing"))
    assert drain.passes == 0 and not drain.left


def test_a_note_gone_before_it_is_read_is_skipped(tmp_path, monkeypatch):
    """Without flock (Windows) another update can read and delete a note
    between this one listing it and opening it."""
    db = tmp_path / "graph.db"
    kept = record_pending_update(db, ["a.py"])
    gone = record_pending_update(db, ["b.py"])
    real = pending_updates._note_paths

    def listed_then_gone(*args):
        paths = real(*args)
        if gone.exists():
            gone.unlink()
        return paths

    monkeypatch.setattr(pending_updates, "_note_paths", listed_then_gone)
    batch = read_pending_updates(db)
    assert batch == PendingBatch(notes=(kept,), rescan=False, files=("a.py",))


def test_a_missing_data_directory_has_no_notes(tmp_path):
    assert read_pending_updates(tmp_path / "nowhere" / "graph.db") is None


def test_relative_files_keep_only_paths_inside_the_repository(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)

    assert relative_files(root, [str(root / "src" / "a.py"), "b.py"]) == ["src/a.py", "b.py"]
    assert relative_files(root, [str(root / "a.py"), str(root / "a.py")]) == ["a.py"]
    # Anything it cannot place inside the repository asks for a rescan.
    assert relative_files(root, None) is None
    assert relative_files(root, []) is None
    assert relative_files(root, [str(tmp_path / "elsewhere.py")]) is None
    assert relative_files(root, ["../elsewhere.py"]) is None
    assert relative_files(root, [""]) is None
    too_many = [f"f{i}.py" for i in range(pending_updates._MAX_FILES_PER_NOTE + 1)]
    assert relative_files(root, too_many) is None


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_relative_files_accept_the_resolved_spelling_of_the_root(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    assert relative_files(link, [str(real / "a.py")]) == ["a.py"]


def test_a_note_that_cannot_be_written_is_not_fatal(tmp_path, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(pending_updates.os, "open", refuse)
    assert record_pending_update(tmp_path / "graph.db", ["a.py"]) is None


# --- the drain loop -----------------------------------------------------------


def test_the_drain_stops_at_its_bound_and_leaves_the_rest(tmp_path):
    """A busy writer can keep leaving notes for as long as passes run."""
    db = tmp_path / "graph.db"
    record_pending_update(db, ["a.py"])
    seen: list[PendingBatch] = []

    def run_pass(batch: PendingBatch) -> bool:
        seen.append(batch)
        record_pending_update(db, [f"during{len(seen)}.py"])
        return True

    drain = PendingDrain(db, max_passes=3)
    drain.run(run_pass)

    assert drain.passes == 3 and len(seen) == 3
    assert drain.left
    assert [batch.files for batch in seen] == [("a.py",), ("during1.py",), ("during2.py",)]
    left = read_pending_updates(db)
    assert left is not None and left.files == ("during3.py",)


def test_a_pass_that_does_not_finish_keeps_its_notes(tmp_path):
    db = tmp_path / "graph.db"
    note = record_pending_update(db, ["a.py"])

    drain = PendingDrain(db)
    drain.run(lambda _batch: False)

    assert drain.left and drain.passes == 1
    assert note.exists()


def test_the_drain_looks_again_after_letting_go(tmp_path):
    """A note that lands between the holder's last look and its release."""
    db = tmp_path / "graph.db"
    seen: list[PendingBatch] = []

    class Lock:
        def __init__(self) -> None:
            self.acquired = 0

        def acquire(self) -> bool:
            self.acquired += 1
            return True

        def release(self) -> None:
            pass

    drain = PendingDrain(db)
    drain.run(seen.append)  # nothing waiting yet
    record_pending_update(db, ["late.py"])
    lock = Lock()
    drain.after_release(lock, lambda batch: seen.append(batch) or True)

    assert lock.acquired == 1
    assert [batch.files for batch in seen] == [("late.py",)]
    assert read_pending_updates(db) is None


def test_after_release_leaves_notes_to_whoever_took_the_lock(tmp_path):
    db = tmp_path / "graph.db"
    note = record_pending_update(db, ["a.py"])

    class Taken:
        def acquire(self) -> bool:
            return False

        def release(self) -> None:  # pragma: no cover - never held
            raise AssertionError("released a lock it never took")

    drain = PendingDrain(db)
    drain.after_release(Taken(), lambda _batch: pytest.fail("ran without the lock"))
    assert note.exists()


# --- Windows file behaviour -------------------------------------------------


def test_a_note_that_cannot_be_deleted_is_not_rerun_by_the_same_holder(tmp_path, monkeypatch):
    """Windows refuses to delete a file another process has open.

    The holder must not loop on that note, and must not lose it either: the
    next update does its pass again, which is harmless.
    """
    db = tmp_path / "graph.db"
    note = record_pending_update(db, ["a.py"])
    real_unlink = os.unlink

    def sharing_violation(path, *args, **kwargs):
        if is_pending_note(path):
            raise PermissionError(13, "The process cannot access the file")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(pending_updates.os, "unlink", sharing_violation)
    passes: list[PendingBatch] = []
    drain = PendingDrain(db)
    drain.run(lambda batch: passes.append(batch) or True)
    drain.after_release(_AlwaysFree(), lambda batch: passes.append(batch) or True)

    assert len(passes) == 1
    assert note.exists() and not drain.left

    monkeypatch.setattr(pending_updates.os, "unlink", real_unlink)
    again: list[PendingBatch] = []
    PendingDrain(db).run(lambda batch: again.append(batch) or True)
    assert len(again) == 1 and not note.exists()


def test_clearing_a_note_someone_else_cleared_is_fine(tmp_path):
    """Without flock (Windows) two updates can read the same note."""
    db = tmp_path / "graph.db"
    note = record_pending_update(db, ["a.py"])
    note.unlink()
    assert clear_pending_notes([note]) == {note.name}


def test_a_note_still_open_for_writing_reads_as_a_rescan(tmp_path):
    """A reader can meet a note its writer has not finished. It must not
    lose that writer's edit, so it reads the note as a rescan."""
    db = tmp_path / "graph.db"
    note = tmp_path / "pending-update.99.open.json"
    with open(note, "wb") as handle:
        handle.write(b'{"version":1,"rescan":false,"files":["a')
        handle.flush()
        batch = read_pending_updates(db)
    assert batch is not None and batch.rescan


def test_without_flock_no_update_stands_down_and_notes_are_still_read(repo, monkeypatch):
    """Windows has no flock, so the lock is never contended there. Notes
    left behind (by a copy on another platform, a crash or a full disk) are
    still read, and no new ones are written."""
    monkeypatch.setattr(locking, "_flock_supported", lambda: False)
    new = repo / "delta.py"
    new.write_text("def deltaHelper():\n    return 1\n", encoding="utf-8")
    note = record_pending_update(_db(repo), ["delta.py"])
    holder = WriteLock(_db(repo))
    assert holder.acquire()
    try:
        result = build_or_update_graph(repo_root=str(repo), postprocess="none")
    finally:
        holder.release()

    assert result["status"] == "ok"
    assert "pending_noted" not in result
    assert not note.exists()
    assert "deltaHelper" in _names(repo, "delta.py")
    assert _notes(repo) == []


class _AlwaysFree:
    def acquire(self) -> bool:
        return True

    def release(self) -> None:
        pass


# --- build and update ---------------------------------------------------------


@flock_only
def test_an_edit_made_while_the_lock_is_held_reaches_the_graph(repo, monkeypatch):
    skipped: list[dict] = []

    def edit_then_hook(call: int) -> None:
        if call == 1:
            path = _edit(repo, "alpha.py", "savedDuringUpdate")
            skipped.append(_hook(repo, path))

    counting = _CountingUpdate(monkeypatch, edit_then_hook)
    (repo / "beta.py").write_text("def betaHelper():\n    return 3\n", encoding="utf-8")

    result = build_or_update_graph(repo_root=str(repo), postprocess="minimal")

    assert skipped[0]["status"] == "contended"
    assert skipped[0]["pending_noted"] is True
    assert "left a note" in skipped[0]["summary"]
    # Canary: the update had already read alpha.py when it was edited.
    assert counting.calls[0] is None
    assert counting.calls[1:] == [["alpha.py"]]
    assert "savedDuringUpdate" in _names(repo, "alpha.py")
    assert result["status"] == "ok"
    assert result["pending_passes"] == 1
    assert result["pending_files_updated"] == 1
    assert "pending_left" not in result
    assert _notes(repo) == []


_SLOW_UPDATE = """
import sys, time
from pathlib import Path
from code_review_graph.tools import build

real = build.incremental_update
calls = []

def slow(*args, **kwargs):
    result = real(*args, **kwargs)
    calls.append(kwargs.get("changed_files"))
    if len(calls) == 1:
        print("READ", flush=True)
        go = Path(sys.argv[2])
        deadline = time.monotonic() + 60
        while not go.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    return result

build.incremental_update = slow
result = build.build_or_update_graph(repo_root=sys.argv[1], postprocess="minimal")
print("PASSES", result.get("pending_passes"), calls, flush=True)
"""


@flock_only
def test_the_edit_hook_in_another_process_reaches_the_graph(repo, tmp_path):
    """The whole path across processes: an update that already read the
    file, the real ``hook-update`` command standing down, and the extra pass."""
    go = tmp_path / "go"
    (repo / "beta.py").write_text("def betaHelper():\n    return 3\n", encoding="utf-8")
    holder = subprocess.Popen(
        [sys.executable, "-c", _SLOW_UPDATE, str(repo), str(go)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "READ", holder.stderr.read()
        path = _edit(repo, "alpha.py", "fromAnotherProcess")
        payload = {"cwd": str(repo), "tool_input": {"file_path": str(path)}}
        hook = subprocess.run(
            [sys.executable, "-m", "code_review_graph", "hook-update"],
            input=json.dumps(payload), text=True, capture_output=True, timeout=120,
        )
        assert hook.returncode == 0, hook.stderr
        assert "fromAnotherProcess" not in _names(repo, "alpha.py")
        batch = read_pending_updates(_db(repo))
        assert batch is not None and batch.files == ("alpha.py",)
        go.touch()
        out, err = holder.communicate(timeout=120)
    finally:
        go.touch()
        if holder.poll() is None:  # pragma: no cover - cleanup only
            holder.kill()
            holder.wait(timeout=_BOUND)

    assert holder.returncode == 0, err
    assert "PASSES 1 [None, ['alpha.py']]" in out, out + err
    assert "fromAnotherProcess" in _names(repo, "alpha.py")
    assert _notes(repo) == []


@flock_only
def test_several_skipped_hooks_merge_into_one_extra_pass(repo, monkeypatch):
    def burst(call: int) -> None:
        if call == 1:
            for name in ("alpha.py", "beta.py", "gamma.py"):
                stem = Path(name).stem
                assert _hook(repo, _edit(repo, name, f"{stem}Late"))["status"] == "contended"
            assert len(_notes(repo)) == 3

    counting = _CountingUpdate(monkeypatch, burst)
    (repo / "beta.py").write_text("def betaHelper():\n    return 3\n", encoding="utf-8")

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert len(counting.calls) == 2, counting.calls
    assert sorted(counting.calls[1]) == ["alpha.py", "beta.py", "gamma.py"]
    assert result["pending_passes"] == 1
    for name in ("alpha", "beta", "gamma"):
        assert f"{name}Late" in _names(repo, f"{name}.py")
    assert _notes(repo) == []


@flock_only
def test_a_skipped_shell_command_asks_for_a_rescan(repo, monkeypatch):
    """No file in the payload: the extra pass reads every file."""

    def shell(call: int) -> None:
        if call == 1:
            _edit(repo, "gamma.py", "fromShell")
            outcome = build_or_update_graph(repo_root=str(repo), postprocess="none")
            assert outcome["status"] == "contended" and outcome["pending_noted"]

    counting = _CountingUpdate(monkeypatch, shell)
    (repo / "beta.py").write_text("def betaHelper():\n    return 3\n", encoding="utf-8")

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert counting.calls == [None, None]
    assert result["pending_passes"] == 1
    assert "fromShell" in _names(repo, "gamma.py")


@flock_only
def test_the_extra_passes_stop_at_the_bound(repo, monkeypatch):
    """Every pass is met by a new edit: the loop stops, and the rest waits."""
    monkeypatch.setattr(pending_updates, "MAX_PENDING_PASSES", 2)

    def keep_editing(call: int) -> None:
        _hook(repo, _edit(repo, "alpha.py", f"edit{call}"))

    counting = _CountingUpdate(monkeypatch, keep_editing)
    (repo / "beta.py").write_text("def betaHelper():\n    return 3\n", encoding="utf-8")

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert len(counting.calls) == 3, "one run plus two extra passes"
    assert result["pending_passes"] == 2
    assert result["pending_left"] is True
    assert any("left for the next update" in w for w in result["warnings"])
    assert "edit3" not in _names(repo, "alpha.py")
    assert len(_notes(repo)) == 1

    # The next update picks the rest up.
    counting.during = None
    follow = build_or_update_graph(repo_root=str(repo), postprocess="none")
    assert follow["status"] == "ok"
    assert "edit3" in _names(repo, "alpha.py")
    assert _notes(repo) == []


@flock_only
def test_a_note_landing_while_the_holder_lets_go_is_not_stranded(repo, monkeypatch):
    """The holder looks for notes, then releases. A note written between the
    two, by a run whose second try still found the lock held, is picked up
    by the holder's look after the release."""
    real_run = PendingDrain.run
    fired: list[dict] = []

    def last_look_then_a_note(self, run_pass):
        real_run(self, run_pass)
        if not fired:
            fired.append(_hook(repo, _edit(repo, "gamma.py", "atRelease")))

    monkeypatch.setattr(PendingDrain, "run", last_look_then_a_note)
    (repo / "beta.py").write_text("def betaHelper():\n    return 3\n", encoding="utf-8")

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert fired[0]["status"] == "contended" and fired[0]["pending_noted"]
    assert result["pending_passes"] == 1
    assert "atRelease" in _names(repo, "gamma.py")
    assert _notes(repo) == []


@flock_only
def test_a_run_whose_holder_let_go_before_its_note_landed_does_the_work(repo, monkeypatch):
    """The holder finished between the first try and the note: no one else
    will read the note, so the run that wrote it takes the lock and runs."""
    holder = WriteLock(_db(repo))
    assert holder.acquire()
    real_record = build_module.record_pending_update

    def holder_finishes_first(db_path, files):
        holder.release()
        return real_record(db_path, files)

    monkeypatch.setattr(build_module, "record_pending_update", holder_finishes_first)
    path = _edit(repo, "alpha.py", "ranItself")

    result = _hook(repo, path)

    assert result["status"] == "ok", result
    assert "ranItself" in _names(repo, "alpha.py")
    assert _notes(repo) == []


@flock_only
def test_a_stale_note_from_a_killed_holder_is_picked_up_by_the_next_update(repo):
    """The holder was killed during its extra pass. Notes are deleted only
    after their pass, so the note survives and the next update reads it."""
    script = """
import sys, time
from pathlib import Path
from code_review_graph.locking import WriteLock
from code_review_graph.pending_updates import PendingDrain, record_pending_update

db = Path(sys.argv[1])
lock = WriteLock(db)
assert lock.acquire()
record_pending_update(db, [sys.argv[2]])

def stuck(_batch):
    print("PASS", flush=True)
    time.sleep(120)
    return True

PendingDrain(db).run(stuck)
"""
    (repo / "epsilon.py").write_text("def epsilonHelper():\n    return 1\n", encoding="utf-8")
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(_db(repo)), "epsilon.py"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "PASS", child.stderr.read()
        child.kill()
        child.wait(timeout=_BOUND)
    finally:
        if child.poll() is None:  # pragma: no cover - cleanup only
            child.kill()
            child.wait(timeout=_BOUND)

    assert len(_notes(repo)) == 1, "a killed holder lost the note"
    assert "epsilonHelper" not in _names(repo, "epsilon.py")

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert result["pending_passes"] == 1
    assert "epsilonHelper" in _names(repo, "epsilon.py")
    assert _notes(repo) == []


@flock_only
def test_a_stale_rescan_note_is_answered_by_the_next_run_itself(repo, monkeypatch):
    """A rescan note asks for what any update does anyway: no second pass."""
    record_pending_update(_db(repo), None)
    counting = _CountingUpdate(monkeypatch)
    _edit(repo, "beta.py", "changedOffline")

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert len(counting.calls) == 1
    assert "pending_passes" not in result
    assert "changedOffline" in _names(repo, "beta.py")
    assert _notes(repo) == []


@flock_only
def test_a_failed_run_leaves_the_notes_alone(repo, monkeypatch):
    note = record_pending_update(_db(repo), None)

    def broken(*_args, **_kwargs):
        raise RuntimeError("change discovery failed")

    monkeypatch.setattr(build_module, "incremental_update", broken)
    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert result["status"] == "error"
    assert note.exists()


@flock_only
def test_a_failed_extra_pass_keeps_its_notes_and_says_so(repo, monkeypatch):
    def hook_then_break(call: int) -> None:
        if call == 1:
            _hook(repo, _edit(repo, "alpha.py", "neverStored"))
            monkeypatch.setattr(
                build_module, "_build_or_update_locked",
                lambda *a, **k: (_ for _ in ()).throw(OSError("disk went away")),
            )

    _CountingUpdate(monkeypatch, hook_then_break)
    (repo / "beta.py").write_text("def betaHelper():\n    return 3\n", encoding="utf-8")

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert result["status"] == "ok"
    assert result["pending_left"] is True
    assert any("disk went away" in w for w in result["warnings"])
    assert len(_notes(repo)) == 1


@flock_only
def test_a_skip_that_cannot_leave_a_note_says_so(repo, monkeypatch):
    holder = WriteLock(_db(repo))
    assert holder.acquire()
    monkeypatch.setattr(build_module, "record_pending_update", lambda *_a: None)
    try:
        result = build_or_update_graph(repo_root=str(repo), postprocess="none")
    finally:
        holder.release()

    assert result["status"] == "contended"
    assert result["pending_noted"] is False
    assert "repeating the work" in result["summary"]


@flock_only
def test_the_cli_says_a_note_was_left(repo, monkeypatch, capsys):
    holder = WriteLock(_db(repo))
    assert holder.acquire()
    monkeypatch.setattr(sys, "argv", ["code-review-graph", "update", "--repo", str(repo)])
    try:
        with pytest.raises(SystemExit) as caught:
            cli.main()
    finally:
        holder.release()

    assert caught.value.code == cli.EXIT_TEMPFAIL
    assert "left a note" in capsys.readouterr().err
    batch = read_pending_updates(_db(repo))
    assert batch is not None and batch.rescan


@flock_only
def test_the_edit_hook_names_the_file_in_its_note(repo, monkeypatch):
    holder = WriteLock(_db(repo))
    assert holder.acquire()
    path = _edit(repo, "beta.py", "hookEdit")
    payload = {"cwd": str(repo), "tool_input": {"file_path": str(path)}}
    monkeypatch.setattr(hook_update.sys, "stdin", _Stdin(json.dumps(payload)))
    try:
        hook_update.run_update_hook()
    finally:
        holder.release()

    batch = read_pending_updates(_db(repo))
    assert batch is not None and batch.files == ("beta.py",)


class _Stdin:
    def __init__(self, text: str) -> None:
        self.buffer = _Bytes(text.encode("utf-8"))


class _Bytes:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


# --- writers that are not updates ---------------------------------------------


@flock_only
def test_postprocess_runs_the_update_a_skipped_hook_left_behind(repo, monkeypatch):
    from code_review_graph import search

    real = search.rebuild_fts_index
    fired: list[dict] = []

    def hook_during_postprocess(store):
        if not fired:
            fired.append(_hook(repo, _edit(repo, "alpha.py", "duringPostprocess")))
        return real(store)

    monkeypatch.setattr(search, "rebuild_fts_index", hook_during_postprocess)

    result = run_postprocess(repo_root=str(repo), flows=False, communities=False)

    assert fired[0]["status"] == "contended"
    assert result["pending_update"]["status"] == "ok"
    assert "duringPostprocess" in _names(repo, "alpha.py")
    assert _notes(repo) == []


@flock_only
def test_embed_runs_the_update_a_skipped_hook_left_behind(repo, monkeypatch):
    class FakeEmbeddingStore:
        available = True

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def count(self) -> int:
            return 1

        def close(self) -> None:
            pass

    def embed_all(_store, _emb_store):
        assert _hook(repo, _edit(repo, "beta.py", "duringEmbed"))["status"] == "contended"
        return 1

    monkeypatch.setattr(docs_module, "EmbeddingStore", FakeEmbeddingStore)
    monkeypatch.setattr(docs_module, "embed_all_nodes", embed_all)

    result = docs_module.embed_graph(repo_root=str(repo))

    assert result["status"] == "ok"
    assert result["pending_update"]["status"] == "ok"
    assert "duringEmbed" in _names(repo, "beta.py")


@flock_only
def test_forget_runs_the_update_a_skipped_hook_left_behind(repo, monkeypatch):
    real = cli._match_files_to_forget

    def hook_during_forget(*args, **kwargs):
        assert _hook(repo, _edit(repo, "beta.py", "duringForget"))["status"] == "contended"
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "_match_files_to_forget", hook_during_forget)
    monkeypatch.setattr(
        sys, "argv", ["code-review-graph", "forget", "gamma.py", "--repo", str(repo)],
    )
    cli.main()

    assert "duringForget" in _names(repo, "beta.py")
    assert _notes(repo) == []


# --- watch --------------------------------------------------------------------


def _modified(path: Path):
    from watchdog.events import FileModifiedEvent

    return FileModifiedEvent(str(path))


@flock_only
def test_a_hook_skipped_during_a_watch_batch_reaches_the_graph(repo):
    """The watcher holds the lock for its batch; a hook for a file the
    watcher saw no event for stands down, and the batch adds it."""
    fired: list[dict] = []

    def on_files_updated(_store):
        if not fired:
            fired.append(_hook(repo, _edit(repo, "gamma.py", "hookDuringWatch")))

    with GraphStore(_db(repo)) as store:
        handler = incremental._create_watch_handler(repo, store, on_files_updated)
        handler.process([_modified(_edit(repo, "alpha.py", "watched"))])
        handler.raise_if_failed()

    assert fired[0]["status"] == "contended" and fired[0]["pending_noted"]
    assert "watched" in _names(repo, "alpha.py")
    assert "hookDuringWatch" in _names(repo, "gamma.py")
    assert _notes(repo) == []


@flock_only
def test_a_waiting_watch_batch_leaves_one_note_and_answers_it_itself(repo):
    holder = WriteLock(_db(repo))
    assert holder.acquire()
    with GraphStore(_db(repo)) as store:
        handler = incremental._create_watch_handler(repo, store, None)
        handler.start()
        try:
            handler.dispatch(_modified(_edit(repo, "beta.py", "afterHolder")))
            assert _wait_for(lambda: len(_notes(repo)) == 1)
            time.sleep(0.5)  # ten more debounces, all still waiting
            assert len(_notes(repo)) == 1, "a waiting batch left a note per retry"
            batch = read_pending_updates(_db(repo))
            assert batch is not None and batch.files == ("beta.py",)

            holder.release()
            assert _wait_for(lambda: "afterHolder" in _names(repo, "beta.py"))
            assert _wait_for(lambda: _notes(repo) == [])
        finally:
            holder.release()
            handler.stop()
        handler.raise_if_failed()


@flock_only
def test_a_watch_update_that_stands_down_is_read_by_the_holder(repo):
    """The note a waiting watcher leaves is for the holder too: it adds the
    change before it lets go, even if the watcher never retries."""
    with GraphStore(_db(repo)) as store:
        watcher = incremental._create_watch_handler(repo, store, None)
        holder_lock = WriteLock(_db(repo))
        assert holder_lock.acquire()
        try:
            watcher.process([_modified(_edit(repo, "alpha.py", "fromWatcher"))])
        finally:
            holder_lock.release()

    batch = read_pending_updates(_db(repo))
    assert batch is not None and batch.files == ("alpha.py",)
    result = build_or_update_graph(repo_root=str(repo), postprocess="none")
    assert result["pending_passes"] == 1
    assert "fromWatcher" in _names(repo, "alpha.py")


@flock_only
def test_watch_startup_picks_up_a_stale_note(repo, monkeypatch):
    """Start-up reconciliation only rereads files the graph holds. A note
    from a killed process naming a new file is what brings it in."""
    from tests.test_watch_robustness import FakeObserver

    monkeypatch.setattr("watchdog.observers.Observer", FakeObserver)
    (repo / "zeta.py").write_text("def zetaHelper():\n    return 1\n", encoding="utf-8")
    record_pending_update(_db(repo), ["zeta.py"])
    store = GraphStore(_db(repo))
    stop = threading.Event()
    outcome: dict = {}

    def run() -> None:
        try:
            incremental.watch(repo, store, stop_event=stop)
        except BaseException as exc:  # noqa: BLE001 - the test inspects it
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert _wait_for(lambda: "zetaHelper" in _names(repo, "zeta.py"))
        assert _wait_for(lambda: _notes(repo) == [])
    finally:
        stop.set()
        thread.join(timeout=_BOUND)
        store.close()
    assert outcome == {}


def test_a_watcher_ignores_events_for_notes(tmp_path):
    from watchdog.events import FileCreatedEvent, FileDeletedEvent

    data = tmp_path / "data"
    data.mkdir()
    note = data / "pending-update.1.abc.json"
    assert incremental._event_only_touches_notes(FileCreatedEvent(str(note)), data)
    assert incremental._event_only_touches_notes(FileDeletedEvent(str(note)), data)
    assert not incremental._event_only_touches_notes(
        FileCreatedEvent(str(tmp_path / "pending-update.1.abc.json")), data,
    )
    assert not incremental._event_only_touches_notes(
        FileCreatedEvent(str(data / "notes.json")), data,
    )


def _wait_for(condition, bound: float = _BOUND) -> bool:
    deadline = time.monotonic() + bound
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False
