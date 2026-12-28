"""An edit saved while another write holds the lock still reaches the graph.

A hook or watch batch that finds the write lock held stands down. The running
update may already have read the edited file, so the run that stands down
leaves a pending-update note in the data directory, and the lock holder runs
one more incremental pass for the notes before it lets go. These tests pin:

* an edit made during a held lock reaches the graph, from this process or
  another one, and several skipped hooks merge into one extra pass;
* after a bounded number of passes the rest go to an update in the
  background, so no edit waits for "the next update";
* a note naming a file the graph does not hold yet asks for a rescan, so
  Git-ignored and install files stay out;
* a note left by a killed process is picked up by the next update;
* notes are capped in number, and old ones read as a rescan;
* the watcher leaves notes and reads them, and writers that are not updates
  (``postprocess``, ``embed``, ``forget``) run the update they held up;
* Windows file behaviour: no ``flock`` there, and a file another process has
  open cannot be deleted.

Added in PR #1351.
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

from code_review_graph import cli, incremental, locking, pending_updates
from code_review_graph.errors import ChangeDiscoveryError
from code_review_graph.graph import GraphStore
from code_review_graph.install_manifest import manifest_path
from code_review_graph.locking import WriteLock
from code_review_graph.pending_updates import (
    PendingBatch,
    PendingDrain,
    is_pending_note,
    pending_notes,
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
    return pending_notes(_db(repo))


def _hook(repo: Path, path: Path) -> dict:
    """What the edit hook does, with the result kept for the test to read."""
    return build_or_update_graph(
        full_rebuild=False, repo_root=str(repo), postprocess="minimal",
        edited_files=[str(path)],
    )


def _touch_beta(repo: Path) -> None:
    """A change for the holder's own update to read."""
    (repo / "beta.py").write_text("def betaHelper():\n    return 3\n", encoding="utf-8")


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


class _AlwaysFree:
    def acquire(self) -> bool:
        return True

    def release(self) -> None:
        pass


def _no_background(monkeypatch) -> None:
    def refuse(_root):  # pragma: no cover - only runs when the test fails
        pytest.fail("started an update in the background")

    monkeypatch.setattr(pending_updates, "start_background_update", refuse)


# --- the notes themselves -----------------------------------------------------


def _note(changes: dict) -> bytes:
    """A note naming ``a.py``, written now, with *changes* on top."""
    payload = {"version": 1, "rescan": False, "files": ["a.py"], "created": time.time()}
    return json.dumps({**payload, **changes}).encode("ascii")


def test_several_notes_merge_into_one_batch(tmp_path):
    db = tmp_path / "data" / "graph.db"
    first = record_pending_update(db, ["a.py", "b.py"])
    second = record_pending_update(db, ["b.py", "c.py"])

    assert first is not None and first.parent == db.parent and is_pending_note(first)
    assert first != second, "every note gets its own file"
    batch = read_pending_updates(db)
    assert batch is not None and set(batch.notes) == {first, second}
    assert not batch.rescan and sorted(batch.files) == ["a.py", "b.py", "c.py"]

    record_pending_update(db, None)
    merged = read_pending_updates(db)
    assert merged is not None and merged.rescan and merged.files == ()


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b'{"version":1,"rescan":false,"files":["a.p', id="cut-short"),
        pytest.param(b"[1, 2, 3]", id="not-an-object"),
        pytest.param(json.dumps({"rescan": False, "files": ["../out.py"]}).encode(), id="dot-dot"),
        pytest.param(json.dumps({"rescan": False, "files": ["/etc/x.py"]}).encode(), id="absolute"),
        pytest.param(json.dumps({"rescan": False, "files": ["C:\\x.py"]}).encode(), id="drive"),
        pytest.param(json.dumps({"rescan": False, "files": ["a.py"]}).encode(), id="no-date"),
        pytest.param(b" " * ((1 << 20) + 1), id="too-large"),
        pytest.param(b"[" * 200_000, id="nested"),
        pytest.param(_note({"created": 10**400}), id="huge-date"),
        pytest.param(_note({"created": float("nan")}), id="nan-date"),
        pytest.param(_note({"created": float("inf")}), id="endless-date"),
        pytest.param(_note({"created": time.time() + 86_400}), id="future-date"),
        pytest.param(_note({"created": True}), id="bool-date"),
        pytest.param(_note({"files": ["src\\a.py"]}), id="backslash"),
        pytest.param(_note({"files": ["\ud800.py"]}), id="lone-surrogate"),
    ],
)
def test_a_note_that_cannot_be_trusted_asks_for_a_rescan(tmp_path, content):
    """A note cut short by a crash, or not written by this module, asks for
    the widest pass rather than none."""
    db = tmp_path / "graph.db"
    (tmp_path / "pending-update.1.bad.json").write_bytes(content)

    batch = read_pending_updates(db)
    assert batch is not None and batch.rescan


def test_only_note_files_are_notes(tmp_path):
    """Folders and broken links with a note's name could never be read or
    deleted, so a holder would look for ever."""
    db = tmp_path / "graph.db"
    for name in ("graph.db", "write.lock", "pending-update.json.tmp", "pending-update"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    (tmp_path / "pending-update.1.folder.json").mkdir()
    if sys.platform != "win32":
        (tmp_path / "pending-update.2.link.json").symlink_to(tmp_path / "missing")

    assert read_pending_updates(db) is None
    assert read_pending_updates(tmp_path / "nowhere" / "graph.db") is None
    drain = PendingDrain(db, tmp_path)
    drain.after_release(_AlwaysFree(), lambda _batch: pytest.fail("ran a pass for nothing"))
    assert drain.passes == 0 and not drain.left and not drain.handed_off


def test_too_many_notes_fold_into_one_rescan(tmp_path, monkeypatch):
    monkeypatch.setattr(pending_updates, "_MAX_NOTES", 3)
    db = tmp_path / "graph.db"
    for name in ("a.py", "b.py", "c.py"):
        record_pending_update(db, [name])

    last = record_pending_update(db, ["d.py"])

    assert pending_notes(db) == [last]
    batch = read_pending_updates(db)
    assert batch is not None and batch.rescan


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


# --- Windows file behaviour -------------------------------------------------


def test_a_note_that_cannot_be_deleted_is_not_rerun_by_the_same_holder(tmp_path, monkeypatch):
    """Windows refuses to delete a file another process has open.

    The holder must not loop on that note, and must not lose it either: the
    next update does its pass again, which is harmless.
    """
    db = tmp_path / "graph.db"
    note = record_pending_update(db, ["a.py"])
    real_unlink = os.unlink
    _no_background(monkeypatch)

    def sharing_violation(path, *args, **kwargs):
        if is_pending_note(path):
            raise PermissionError(13, "The process cannot access the file")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(pending_updates.os, "unlink", sharing_violation)
    passes: list[PendingBatch] = []
    drain = PendingDrain(db, tmp_path)
    drain.run(lambda batch: passes.append(batch) or True)
    drain.after_release(_AlwaysFree(), lambda batch: passes.append(batch) or True)

    assert len(passes) == 1
    assert note.exists() and not drain.left

    monkeypatch.setattr(pending_updates.os, "unlink", real_unlink)
    again: list[PendingBatch] = []
    PendingDrain(db, tmp_path).run(lambda batch: again.append(batch) or True)
    assert len(again) == 1 and not note.exists()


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


# --- build and update ---------------------------------------------------------


@flock_only
def test_edits_made_while_the_lock_is_held_reach_the_graph_in_one_pass(repo, monkeypatch):
    skipped: list[dict] = []

    def edit_then_hook(call: int) -> None:
        if call == 1:
            for name in ("alpha.py", "gamma.py"):
                path = _edit(repo, name, f"{Path(name).stem}Late")
                skipped.append(_hook(repo, path))

    counting = _CountingUpdate(monkeypatch, edit_then_hook)
    _touch_beta(repo)

    result = build_or_update_graph(repo_root=str(repo), postprocess="minimal")

    assert [s["status"] for s in skipped] == ["contended", "contended"]
    assert all(s["pending_noted"] is True for s in skipped)
    assert "left a note" in skipped[0]["summary"]
    # Canary: the update had already read both files when they were edited.
    assert counting.calls[0] is None
    assert len(counting.calls) == 2 and sorted(counting.calls[1]) == ["alpha.py", "gamma.py"]
    assert "alphaLate" in _names(repo, "alpha.py")
    assert "gammaLate" in _names(repo, "gamma.py")
    assert result["status"] == "ok"
    assert result["pending_passes"] == 1
    assert result["pending_files_updated"] == 2
    assert "pending_left" not in result and "pending_background" not in result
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
    _touch_beta(repo)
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
def test_a_skipped_shell_command_asks_for_a_rescan(repo, monkeypatch):
    """No file in the payload: the extra pass reads every file."""

    def shell(call: int) -> None:
        if call == 1:
            _edit(repo, "gamma.py", "fromShell")
            outcome = build_or_update_graph(repo_root=str(repo), postprocess="none")
            assert outcome["status"] == "contended" and outcome["pending_noted"]

    counting = _CountingUpdate(monkeypatch, shell)
    _touch_beta(repo)

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert counting.calls == [None, None]
    assert result["pending_passes"] == 1
    assert "fromShell" in _names(repo, "gamma.py")


@flock_only
def test_a_skipped_edit_to_the_ignore_file_asks_for_a_rescan(repo, monkeypatch):
    """A pass over the named file alone would keep a newly ignored file."""
    ignore = repo / ".code-review-graphignore"

    def edit_ignore(call: int) -> None:
        if call == 1:
            ignore.write_text("gamma.py\n", encoding="utf-8")
            assert _hook(repo, ignore)["pending_noted"] is True

    counting = _CountingUpdate(monkeypatch, edit_ignore)
    _touch_beta(repo)

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert counting.calls == [None, None]
    assert result["pending_passes"] == 1
    assert _names(repo, "gamma.py") == set()
    assert _notes(repo) == []


@flock_only
@pytest.mark.parametrize("kind", ["git-ignored", "install-file", "new"])
def test_a_named_file_the_graph_does_not_hold_asks_for_a_rescan(repo, monkeypatch, kind):
    """A pass over a named new file would skip Git's ignore rules and the
    install manifest. A rescan keeps the graph the same as with no other
    write running: ignored and install files stay out, a new file goes in."""
    name = {"git-ignored": "secret.py", "install-file": "hooks/crg.py", "new": "delta.py"}[kind]
    if kind == "git-ignored":
        (repo / ".gitignore").write_text("secret.py\n", encoding="utf-8")
        _git(repo, "add", ".gitignore")
        _git(repo, "commit", "-q", "-m", "ignore")
    elif kind == "install-file":
        manifest_path(repo).write_text(
            json.dumps({"version": 1, "files": [name]}), encoding="utf-8",
        )
    path = repo / name
    path.parent.mkdir(exist_ok=True)

    def add_file(call: int) -> None:
        if call == 1:
            path.write_text("def addedHelper():\n    return 1\n", encoding="utf-8")
            assert _hook(repo, path)["pending_noted"] is True

    counting = _CountingUpdate(monkeypatch, add_file)
    _touch_beta(repo)

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert counting.calls == [None, None]
    assert result["pending_passes"] == 1
    held = "addedHelper" in _names(repo, name)
    assert held is (kind == "new")
    assert _notes(repo) == []


@flock_only
def test_a_backslash_in_a_named_file_asks_for_a_rescan(repo, monkeypatch):
    """On macOS and Linux a backslash is part of a file name, but graph paths
    read it as a folder break. A pass over the Git-ignored file ``src\\a.py``
    would store it as the tracked ``src/a.py`` and replace that file's nodes."""
    tracked = repo / "src" / "a.py"
    tracked.parent.mkdir()
    tracked.write_text("def trackedHelper():\n    return 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text("src\\\\a.py\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "src")
    assert build_or_update_graph(repo_root=str(repo), postprocess="none")["status"] == "ok"
    ignored = repo / "src\\a.py"

    def add_file(call: int) -> None:
        if call == 1:
            ignored.write_text("def ignoredHelper():\n    return 1\n", encoding="utf-8")
            assert _hook(repo, ignored)["pending_noted"] is True

    counting = _CountingUpdate(monkeypatch, add_file)
    _touch_beta(repo)

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert counting.calls == [None, None]
    assert result["pending_passes"] == 1
    assert _names(repo, "src/a.py") >= {"trackedHelper"}
    assert "ignoredHelper" not in _names(repo, "src/a.py")
    assert _notes(repo) == []


@flock_only
def test_a_pass_for_named_files_keeps_the_commit_the_graph_was_built_at(repo, monkeypatch):
    """A cherry-pick runs no crg hook. If the pass for the edited file moved
    the stored commit to the new HEAD, no later update would find the file
    the cherry-pick added."""
    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "delta.py").write_text("def deltaHelper():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "delta.py")
    _git(repo, "commit", "-q", "-m", "delta")
    _git(repo, "checkout", "-q", "-")

    def edit_then_cherry_pick(call: int) -> None:
        if call == 1:
            assert _hook(repo, _edit(repo, "alpha.py", "alphaLate"))["pending_noted"] is True
            _git(repo, "cherry-pick", "side")

    counting = _CountingUpdate(monkeypatch, edit_then_cherry_pick)
    _touch_beta(repo)

    build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert counting.calls == [None, ["alpha.py"]]
    assert "alphaLate" in _names(repo, "alpha.py")
    later = build_or_update_graph(repo_root=str(repo), postprocess="none")
    assert "delta.py" in later["changed_files"]
    assert "deltaHelper" in _names(repo, "delta.py")


@flock_only
def test_notes_left_after_the_bound_go_to_an_update_in_the_background(repo, monkeypatch):
    """Every pass is met by a new edit. The holder stops at the bound, and as
    a hook or an MCP call has no one to warn, an update in the background
    adds the rest."""
    monkeypatch.setattr(pending_updates, "MAX_PENDING_PASSES", 2)
    started: list[subprocess.Popen | None] = []
    real_start = pending_updates.start_background_update

    def start(root: Path):
        started.append(real_start(root))
        return started[-1]

    monkeypatch.setattr(pending_updates, "start_background_update", start)

    def keep_editing(call: int) -> None:
        _hook(repo, _edit(repo, "alpha.py", f"edit{call}"))

    counting = _CountingUpdate(monkeypatch, keep_editing)
    _touch_beta(repo)

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")
    counting.during = None

    assert len(counting.calls) == 3, "one run plus two extra passes"
    assert result["pending_passes"] == 2
    assert result["pending_background"] is True
    assert "pending_left" not in result
    assert len(started) == 1 and started[0] is not None
    assert started[0].wait(timeout=120) == 0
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
    _touch_beta(repo)

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert fired[0]["status"] == "contended" and fired[0]["pending_noted"]
    assert result["pending_passes"] == 1
    assert "atRelease" in _names(repo, "gamma.py")
    assert _notes(repo) == []


@flock_only
def test_a_run_whose_holder_let_go_before_its_note_landed_does_the_work(repo, monkeypatch):
    """The holder finished between the first try and the note: no one else
    will read the note, so the run that wrote it takes the lock and runs,
    without a second pass for its own note."""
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
    assert "pending_passes" not in result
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

PendingDrain(db, db.parent).run(stuck)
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
@pytest.mark.parametrize("kind", ["rescan", "old"])
def test_a_stale_rescan_note_is_answered_by_the_next_run_itself(repo, monkeypatch, kind):
    """A rescan note, or one too old to trust its list, asks for what any
    update does anyway: no second pass, and the note is dropped."""
    if kind == "old":
        monkeypatch.setattr(pending_updates, "_MAX_NOTE_AGE", -1.0)
    record_pending_update(_db(repo), None if kind == "rescan" else ["beta.py"])
    counting = _CountingUpdate(monkeypatch)
    _edit(repo, "beta.py", "changedOffline")

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert len(counting.calls) == 1
    assert "pending_passes" not in result
    assert "changedOffline" in _names(repo, "beta.py")
    assert _notes(repo) == []


@pytest.mark.parametrize("full_rebuild", [False, True])
@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"[" * 200_000, id="nested"),
        pytest.param(_note({"created": 10**400}), id="huge-date"),
        pytest.param(_note({"files": ["\ud800.py"]}), id="lone-surrogate"),
    ],
)
def test_a_crafted_note_does_not_stop_updates(repo, full_rebuild, content):
    """A repository can ship a file with a note's name. JSON nested too deep
    to read, a date too large for a float or a path that is not text must
    still count as a rescan and be cleared, not fail every run."""
    note = _db(repo).parent / "pending-update.1.aaaa.json"
    note.write_bytes(content)
    assert pending_updates.asks_for_rescan(note)
    _edit(repo, "beta.py", "afterNested")

    result = build_or_update_graph(
        full_rebuild=full_rebuild, repo_root=str(repo), postprocess="none",
    )

    assert result["status"] == "ok", result
    assert "afterNested" in _names(repo, "beta.py")
    assert not note.exists()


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
    """A pass that fails would fail again in the background, so its notes
    wait for the next update and the run warns."""
    _no_background(monkeypatch)

    def broken(*_args, **_kwargs):
        raise OSError("disk went away")

    def hook_then_break(call: int) -> None:
        if call == 1:
            _hook(repo, _edit(repo, "alpha.py", "neverStored"))
            counting._real = broken

    counting = _CountingUpdate(monkeypatch, hook_then_break)
    _touch_beta(repo)

    result = build_or_update_graph(repo_root=str(repo), postprocess="none")

    assert result["status"] == "ok"
    assert result["pending_left"] is True
    assert "pending_background" not in result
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

    run_postprocess(repo_root=str(repo), flows=False, communities=False)

    assert fired[0]["status"] == "contended"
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
    assert "duringEmbed" in _names(repo, "beta.py")


@flock_only
@pytest.mark.parametrize("target", ["gamma.py", "nothing.py"], ids=["match", "no-match"])
def test_forget_runs_the_update_a_skipped_hook_left_behind(repo, monkeypatch, target):
    """Also when no file matched, where forget returns early."""
    real = cli._match_files_to_forget

    def hook_during_forget(*args, **kwargs):
        assert _hook(repo, _edit(repo, "beta.py", "duringForget"))["status"] == "contended"
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "_match_files_to_forget", hook_during_forget)
    monkeypatch.setattr(
        sys, "argv", ["code-review-graph", "forget", target, "--repo", str(repo)],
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


@flock_only
@pytest.mark.parametrize("anchor", ["lost", "none"])
def test_a_watcher_note_for_a_new_file_needs_no_stored_commit(repo, anchor):
    """With no usable stored commit, Git cannot say what changed, and a pass
    over stored hashes never adds a file. The pass reads the named files Git
    would take instead: the new file goes in, a Git-ignored one stays out."""
    (repo / ".gitignore").write_text("secret.py\n", encoding="utf-8")
    for name in ("zeta", "secret"):
        (repo / f"{name}.py").write_text(f"def {name}Helper():\n    return 1\n", encoding="utf-8")
    record_pending_update(_db(repo), ["zeta.py", "secret.py"])
    with GraphStore(_db(repo)) as store:
        store.set_metadata("git_head_sha", "0" * 40 if anchor == "lost" else "")
        assert incremental.resolve_incremental_base(repo, store) is None
        handler = incremental._create_watch_handler(repo, store, None)
        drain = PendingDrain(_db(repo), repo)
        drain.run(handler.run_pending_pass)

    assert not drain.left
    assert "zetaHelper" in _names(repo, "zeta.py")
    assert _names(repo, "secret.py") == set()
    assert _notes(repo) == []


@flock_only
def test_a_watcher_note_for_a_new_file_waits_when_git_cannot_answer(repo, monkeypatch):
    """If Git cannot say whether the new file belongs in the graph, the note
    stays for the next update rather than being dropped."""

    def no_git(*_args, **_kwargs):
        raise ChangeDiscoveryError("git is not answering")

    monkeypatch.setattr(incremental, "get_changed_files", no_git)
    monkeypatch.setattr(incremental, "_get_untracked_files", no_git)
    (repo / "zeta.py").write_text("def zetaHelper():\n    return 1\n", encoding="utf-8")
    note = record_pending_update(_db(repo), ["zeta.py"])
    with GraphStore(_db(repo)) as store:
        handler = incremental._create_watch_handler(repo, store, None)
        drain = PendingDrain(_db(repo), repo)
        drain.run(handler.run_pending_pass)

    assert drain.left
    assert note is not None and note.exists()
    assert _names(repo, "zeta.py") == set()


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
