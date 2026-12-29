"""Windows writers of the context-history log take a lock around a roll-over.

PR #1242 (refs #813). The log writer used ``flock`` and ran unguarded on
Windows, so two writers that both saw a full log could each roll it over, and
the second rename threw away the older history. Windows now takes a byte-range
lock on the same lock file with ``msvcrt.locking``.

The real lock runs in the native Windows CI job through
``tests/test_context_history.py``. These tests drive the Windows branch on any
system with a stand-in ``msvcrt``, so a change to that branch is caught here
too.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from code_review_graph import context_history as ch
from code_review_graph.context_history import CallInfo

LOG_NAME = "context-history.jsonl"
LK_UNLCK, LK_LOCK = 0, 1


def _as_windows(monkeypatch, locking) -> list[tuple[int, int, int]]:
    """Send ``context_history`` down its Windows branch with *locking* as msvcrt.

    Only that module sees ``win32``; the rest of the process is untouched.
    Returns the list each call is recorded in as (mode, bytes, offset).
    """
    calls: list[tuple[int, int, int]] = []

    def record(fd: int, mode: int, nbytes: int) -> None:
        calls.append((mode, nbytes, os.lseek(fd, 0, os.SEEK_CUR)))
        locking(fd, mode, nbytes)

    fake = types.ModuleType("msvcrt")
    fake.LK_UNLCK, fake.LK_LOCK = LK_UNLCK, LK_LOCK  # type: ignore[attr-defined]
    fake.locking = record  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(ch, "sys", types.SimpleNamespace(platform="win32"))
    return calls


def _record(data_dir: Path) -> None:
    ch.record_call(
        CallInfo(data_dir=data_dir, tool="detect_changes_tool"),
        baseline=100, returned=10, saved=90,
    )


def test_the_windows_branch_locks_one_byte_before_the_block_runs(tmp_path, monkeypatch):
    calls = _as_windows(monkeypatch, lambda fd, mode, nbytes: None)
    lock = tmp_path / "context-history.lock"

    with ch._locked(lock):
        seen_inside = list(calls)

    assert seen_inside == [(LK_LOCK, 1, 0)]
    # The lock file only marks the lock; nothing is written to it.
    assert lock.stat().st_size == 0


@pytest.mark.skipif(sys.platform == "win32", reason="the real lock runs on Windows")
def test_two_windows_writers_rolling_over_at_once_keep_the_old_log(tmp_path, monkeypatch):
    import fcntl

    def lk_lock(fd: int, mode: int, nbytes: int) -> None:
        # LK_LOCK tries, waits, and tries again until it gets the lock.
        if mode == LK_UNLCK:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return
        for _ in range(200):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                time.sleep(0.02)
        raise OSError(errno.EDEADLK, "lock not granted")

    _as_windows(monkeypatch, lk_lock)
    monkeypatch.setenv("CRG_CONTEXT_HISTORY", "1")
    monkeypatch.setattr(ch, "MAX_BYTES", 600)
    full = "x" * 700 + "\n"
    (tmp_path / LOG_NAME).write_text(full, encoding="utf-8")

    real_replace = os.replace
    other = threading.Thread(target=_record, args=(tmp_path,))

    def slow_first_replace(src, dst):
        # The first writer pauses mid roll-over while the second one runs.
        if other.ident is None:
            other.start()
            other.join(timeout=0.5)
        real_replace(src, dst)

    monkeypatch.setattr(ch.os, "replace", slow_first_replace)
    _record(tmp_path)
    other.join(timeout=5)

    assert not other.is_alive()
    assert (tmp_path / (LOG_NAME + ".1")).read_text(encoding="utf-8") == full
    assert len((tmp_path / LOG_NAME).read_text(encoding="utf-8").splitlines()) == 2
