"""A released write lock names nobody.

The lock file holds the PID of the process that is writing, so a run that has
to stand down can say who holds the graph. ``release`` clears it. Without that,
the next run to look would name a process that finished long ago, or an
unrelated one that got the same number since.

Found by removing the clean-up and seeing no test fail; there is no public
issue number.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from code_review_graph.locking import WriteLock, read_write_lock_holder


@pytest.fixture
def lock(tmp_path: Path) -> WriteLock:
    return WriteLock(tmp_path / "graph.db")


def test_release_clears_the_pid(lock: WriteLock) -> None:
    assert lock.acquire()
    assert lock.path.read_text(encoding="utf-8") == f"{os.getpid()}\n"
    assert lock.holder_pid() == os.getpid()

    lock.release()

    assert lock.path.read_text(encoding="utf-8") == ""
    assert lock.holder_pid() is None
    assert not lock.held


def test_leaving_the_with_block_clears_the_pid(lock: WriteLock) -> None:
    with lock:
        assert lock.holder_pid() == os.getpid()
    assert lock.path.read_text(encoding="utf-8") == ""


def test_a_lock_that_was_refused_leaves_the_holders_pid_alone(lock: WriteLock) -> None:
    """Only the holder may clear the file."""
    second = WriteLock(lock.db_path)
    with lock:
        lock.path.write_text("4321\n", encoding="utf-8")
        assert not second.acquire()
        second.release()
        assert read_write_lock_holder(lock.db_path) == 4321
