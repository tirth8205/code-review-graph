"""Parallel parsing keeps few results waiting for the writer (#1232, PR #1233).

``full_build`` and ``incremental_update`` sent every file to the parse pool at
once with ``executor.map``. On a large repository the finished results piled
up in memory while the single SQLite writer stored them one by one, and an
update of a Firefox checkout was killed for running out of memory. Files now
go to the pool in chunks of up to 20, with at most two chunks per worker
queued or running.

The first version of the fix sent one file per task. In a process pool each
task costs a pickle round trip, which made builds about half again slower, so
these tests also pin the chunking.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from pathlib import Path

import pytest

from code_review_graph import incremental
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update


class _CountingExecutor:
    """Wrap a real pool and record how many files each task carries."""

    def __init__(self, pool: concurrent.futures.Executor) -> None:
        self._pool = pool
        self.task_sizes: list[int] = []

    def submit(self, fn, chunk):  # noqa: ANN001
        self.task_sizes.append(len(chunk))
        return self._pool.submit(fn, chunk)

    def __getattr__(self, name: str):
        return getattr(self._pool, name)

    def __enter__(self) -> _CountingExecutor:
        return self

    def __exit__(self, *exc: object) -> None:
        self._pool.shutdown(wait=True)


def _write_modules(root: Path, count: int) -> list[str]:
    (root / ".git").mkdir(parents=True, exist_ok=True)
    names = []
    for index in range(count):
        name = f"m{index:03d}.py"
        (root / name).write_text(
            f"def f{index}():\n    return g{index}()\n\n\ndef g{index}():\n    return {index}\n",
            encoding="utf-8",
        )
        names.append(name)
    return names


def _graph_rows(store: GraphStore, root: Path) -> tuple[list, list]:
    prefix = str(root)
    nodes = sorted(
        (kind, qualified.replace(prefix, ""))
        for kind, qualified in store._conn.execute(
            "SELECT kind, qualified_name FROM nodes",
        ).fetchall()
    )
    edges = sorted(
        (kind, source.replace(prefix, ""), target.replace(prefix, ""))
        for kind, source, target in store._conn.execute(
            "SELECT kind, source_qualified, target_qualified FROM edges",
        ).fetchall()
    )
    return nodes, edges


def test_slow_writer_holds_at_most_the_window_of_parsed_files(tmp_path, monkeypatch):
    """With a slow writer, parsed files waiting to be stored stay bounded."""
    names = _write_modules(tmp_path, 400)
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
    monkeypatch.delenv("CRG_SERIAL_PARSE", raising=False)
    monkeypatch.setattr(incremental, "_MAX_PARSE_WORKERS", 2)

    lock = threading.Lock()
    counts = {"parsed": 0, "stored": 0, "peak": 0}
    real_parse = incremental._parse_single_file

    def counting_parse(args):  # noqa: ANN001
        result = real_parse(args)
        with lock:
            counts["parsed"] += 1
            counts["peak"] = max(counts["peak"], counts["parsed"] - counts["stored"])
        return result

    monkeypatch.setattr(incremental, "_parse_single_file", counting_parse)
    with GraphStore(tmp_path / "graph.db") as store:
        real_store = store.store_file_nodes_edges

        def slow_store(*args, **kwargs):  # noqa: ANN002, ANN003
            time.sleep(0.002)
            with lock:
                counts["stored"] += 1
            return real_store(*args, **kwargs)

        monkeypatch.setattr(store, "store_file_nodes_edges", slow_store)
        result = full_build(tmp_path, store)

    assert result["errors"] == []
    assert result["files_parsed"] == len(names)
    assert counts["stored"] == len(names)
    # Two workers: four chunks of 20 in flight plus the one being stored.
    assert counts["peak"] <= 5 * 20


def test_process_pool_build_sends_chunks_of_twenty_and_matches_serial(
    tmp_path, monkeypatch,
):
    """A process-pool build sends 20 files per task and stores what serial stores."""
    serial_root = tmp_path / "serial"
    pool_root = tmp_path / "pool"
    names = _write_modules(serial_root, 100)
    _write_modules(pool_root, 100)

    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    with GraphStore(serial_root / "graph.db") as store:
        full_build(serial_root, store)
        serial_rows = _graph_rows(store, serial_root)

    monkeypatch.delenv("CRG_SERIAL_PARSE")
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "process")
    monkeypatch.setattr(incremental, "_MAX_PARSE_WORKERS", 2)
    executors: list[_CountingExecutor] = []

    def make_executor(max_workers: int) -> _CountingExecutor:
        executor = _CountingExecutor(
            concurrent.futures.ProcessPoolExecutor(max_workers=max_workers),
        )
        executors.append(executor)
        return executor

    monkeypatch.setattr(incremental, "_make_executor", make_executor)
    with GraphStore(pool_root / "graph.db") as store:
        result = full_build(pool_root, store)
        pool_rows = _graph_rows(store, pool_root)

    assert result["errors"] == []
    assert result["files_parsed"] == len(names)
    assert len(executors) == 1
    assert executors[0].task_sizes == [20] * 5
    assert pool_rows == serial_rows
    assert serial_rows[0], "the serial build stored nothing"


def test_small_update_still_spreads_over_every_worker(tmp_path, monkeypatch):
    """Sixteen changed files with eight workers go out as sixteen tasks, not one."""
    names = _write_modules(tmp_path, 16)
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        monkeypatch.delenv("CRG_SERIAL_PARSE")
        monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
        monkeypatch.setattr(incremental, "_MAX_PARSE_WORKERS", 8)
        executors: list[_CountingExecutor] = []

        def make_executor(max_workers: int) -> _CountingExecutor:
            executor = _CountingExecutor(
                concurrent.futures.ThreadPoolExecutor(max_workers=max_workers),
            )
            executors.append(executor)
            return executor

        monkeypatch.setattr(incremental, "_make_executor", make_executor)
        for name in names:
            with (tmp_path / name).open("a", encoding="utf-8") as handle:
                handle.write("\n\ndef extra():\n    return 0\n")
        result = incremental_update(tmp_path, store, changed_files=names)

    assert result["errors"] == []
    assert result["files_updated"] == len(names)
    assert executors[0].task_sizes == [1] * len(names)


def test_chunk_keeps_file_order_and_reports_a_bad_file_alone(tmp_path):
    """A file that cannot be read fails alone; the rest of its chunk parses."""
    _write_modules(tmp_path, 2)
    results = incremental._parse_file_chunk([
        ("m000.py", str(tmp_path)),
        ("missing.py", str(tmp_path)),
        ("m001.py", str(tmp_path)),
    ])

    assert [rel for rel, *_rest in results] == ["m000.py", "missing.py", "m001.py"]
    assert [error is None for _rel, _nodes, _edges, error, _hash in results] == [
        True, False, True,
    ]
    assert results[0][1] and results[2][1]


@pytest.mark.parametrize(
    ("file_count", "window", "expected"),
    [
        (1000, 16, [20] * 50),
        (30, 16, [1] * 30),
        (100, 4, [20] * 5),
        (90, 4, [20] * 4 + [10]),
        (12, 4, [3] * 4),
    ],
)
def test_chunk_size_fills_the_window_and_never_exceeds_twenty(file_count, window, expected):
    class _RecordingExecutor:
        def __init__(self) -> None:
            self.task_sizes: list[int] = []

        def submit(self, fn, chunk):  # noqa: ANN001
            self.task_sizes.append(len(chunk))
            future: concurrent.futures.Future = concurrent.futures.Future()
            future.set_result([(rel, [], [], None, "") for rel, _root in chunk])
            return future

    executor = _RecordingExecutor()
    args = [(f"m{index}.py", "/repo") for index in range(file_count)]
    yielded = list(incremental._bounded_parse_results(executor, args, max_outstanding=window))

    assert [rel for rel, *_rest in yielded] == [rel for rel, _root in args]
    assert executor.task_sizes == expected
