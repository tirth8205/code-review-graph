"""One process watches every repository a manifest names (``watch --manifest``).

Real repositories, real graphs, the real watchdog observer: the tests prove
that both repositories are watched by this one process, that an edit reaches
the right graph, that replacing the manifest stops and starts watchers live,
and that a manifest naming an unbuilt graph is refused before anything runs.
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

import code_review_graph.watch_set as watch_set_module
from code_review_graph.daemon import read_watch_health, watch_health_path
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.locking import WriteLock
from code_review_graph.shared_sqlite import UnbuiltCheckoutError
from code_review_graph.watch_set import load_manifest, watch_set


def cli_main_argv(argv: list[str]) -> None:
    """Run the real console entry point with ``argv``."""
    import sys
    from unittest.mock import patch

    from code_review_graph.cli import main

    with patch.object(sys, "argv", ["code-review-graph", *argv]):
        main()

_DEADLINE_SECONDS = 60.0


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CRG_HOME", str(tmp_path / "crg-home"))
    monkeypatch.setenv("CRG_SERIAL_PARSE", "1")


def _repo(root: Path, name: str) -> tuple[Path, Path]:
    repo = root / name
    repo.mkdir()
    (repo / "app.py").write_text("def first():\n    return 1\n", encoding="utf-8")
    data_dir = root / f"{name}-graph"
    data_dir.mkdir()
    with GraphStore(data_dir / "graph.db") as store:
        full_build(repo, store)
    return repo, data_dir


def _write_manifest(path: Path, entries: list[tuple[Path, Path]]) -> None:
    staged = path.with_suffix(".tmp")
    staged.write_text(
        json.dumps({"repos": [{"repo": str(r), "data_dir": str(d)} for r, d in entries]}),
        encoding="utf-8",
    )
    os.replace(staged, path)


def _until(predicate, what: str) -> None:
    deadline = time.monotonic() + _DEADLINE_SECONDS
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.2)


def _watching(repo: Path) -> bool:
    health = read_watch_health(repo)
    return bool(health) and health.get("phase") == "watching"


def _has_function(data_dir: Path, name: str) -> bool:
    with GraphStore(data_dir / "graph.db") as store:
        return any(node.name == name for node in store.get_all_nodes())


class TestWatchSet:
    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGTERM unwinds the CLI")
    def test_shutdown_while_waiting_for_shared_writer(self, tmp_path, monkeypatch):
        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        existing = tmp_path / "existing"
        existing.mkdir()
        with GraphStore(database, checkout=existing):
            pass
        repo = tmp_path / "cold"
        repo.mkdir()
        manifest = tmp_path / "lock.json"
        _write_manifest(manifest, [(repo, tmp_path / "unused")])
        entering = tmp_path / "entering-lock"
        child = """
import sys
from pathlib import Path
from code_review_graph.cli import main
from code_review_graph.locking import WriteLock

acquire = WriteLock.acquire
entering = Path(sys.argv[1])
def notify(lock, **options):
    entering.touch()
    return acquire(lock, **options)
WriteLock.acquire = notify
sys.argv = ['code-review-graph', 'watch', '--manifest', sys.argv[2]]
main()
"""
        writer = WriteLock(database)
        assert writer.acquire()
        try:
            argv = [sys.executable, "-c", child, str(entering), str(manifest)]
            with subprocess.Popen(argv) as cli:
                try:
                    _until(entering.is_file, "the CLI reaching the held write lock")
                    cli.terminate()
                    assert cli.wait(timeout=5) == 0
                    assert writer.holder_pid() == os.getpid()
                    with pytest.raises(UnbuiltCheckoutError):
                        GraphStore(database, checkout=repo, read_only=True)
                finally:
                    if cli.poll() is None:
                        cli.kill()
        finally:
            writer.release()

    def test_shutdown_cancels_cold_shared_build(self, tmp_path, monkeypatch):
        from code_review_graph import incremental
        from code_review_graph.postprocessing import run_post_processing

        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        existing = tmp_path / "existing"
        existing.mkdir()
        with GraphStore(database, checkout=existing):
            pass
        repo = tmp_path / "cold"
        repo.mkdir()
        for name in ("first", "second", "third"):
            (repo / f"{name}.py").write_text(f"def {name}(): return 1\n", encoding="utf-8")
        manifest = tmp_path / "cold.json"
        _write_manifest(manifest, [(repo, tmp_path / "unused")])
        stop = threading.Event()
        entered = threading.Event()
        resume = threading.Event()
        own_stops = []
        parsed = []
        failures = []
        watch = watch_set_module.watch
        parse = incremental._parse_observation

        def own_stop(root, store, **kwargs):
            own_stops.append(kwargs["stop_event"])
            watch(root, store, **kwargs)

        def hold_first(parser, path, *args, **kwargs):
            parsed.append(path.name)
            if not entered.is_set():
                entered.set()
                assert resume.wait(10), "test never resumed the parser"
            return parse(parser, path, *args, **kwargs)

        def run():
            try:
                watch_set(manifest, on_files_updated=run_post_processing, stop_event=stop)
            except BaseException as exc:
                failures.append(exc)

        monkeypatch.setattr(watch_set_module, "watch", own_stop)
        monkeypatch.setattr(incremental, "_parse_observation", hold_first)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            assert entered.wait(10), "watch never entered the cold build"
            stop.set()
            assert own_stops[0].wait(10), "watch never received stop"
        finally:
            resume.set()
            stop.set()
            worker.join(timeout=10)
        assert not worker.is_alive()
        assert failures == []
        assert len(parsed) == 1
        with GraphStore(database, checkout=repo, read_only=True) as store:
            assert not store.has_nodes()
        assert not watch_health_path(repo).exists()

        stop.clear()
        restarted = threading.Thread(target=run, daemon=True)
        restarted.start()
        try:
            _until(lambda: _watching(repo), "the restarted checkout")
            with GraphStore(database, checkout=repo, read_only=True) as store:
                assert {node.name for node in store.get_all_nodes() if node.kind == "Function"} == {
                    "first", "second", "third",
                }
        finally:
            stop.set()
            restarted.join(timeout=10)
        assert not restarted.is_alive()
        assert failures == []

    def test_shutdown_keeps_the_first_manifest_failure(self, tmp_path, monkeypatch, caplog):
        repo, data_dir = _repo(tmp_path, "duplicate")
        other = tmp_path / "other"
        other.mkdir()
        (other / "graph.db").write_bytes((data_dir / "graph.db").read_bytes())
        manifest = tmp_path / "invalid.json"
        _write_manifest(manifest, [(repo, data_dir), (repo, other)])
        stop = watch_set_module.ConfigWatcher.stop

        def fail_after_stop(observer):
            stop(observer)
            raise RuntimeError("secondary observer shutdown failure")

        monkeypatch.setattr(watch_set_module.ConfigWatcher, "stop", fail_after_stop)
        with pytest.raises(ValueError, match="duplicate repository"):
            watch_set(manifest)
        assert "secondary observer shutdown failure" in caplog.text

    def test_one_process_watches_every_repo_and_follows_the_manifest(self, tmp_path, monkeypatch):
        first, first_data = _repo(tmp_path, "first")
        second, second_data = _repo(tmp_path, "second")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(first, first_data), (second, second_data)])
        stop = threading.Event()
        failures: list[BaseException] = []
        manifest_checks = []
        manifest_version = watch_set_module._manifest_version

        def count_check(path):
            manifest_checks.append(path)
            return manifest_version(path)

        monkeypatch.setattr(watch_set_module, "_manifest_version", count_check)

        def run() -> None:
            try:
                watch_set(manifest, stop_event=stop)
            except BaseException as failure:  # surfaced to the test thread
                failures.append(failure)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(first) and _watching(second), "both watchers")
            pids = {read_watch_health(repo)["pid"] for repo in (first, second)}
            assert pids == {os.getpid()}

            (first / "added.py").write_text("def added_later():\n    return 2\n", encoding="utf-8")
            _until(lambda: _has_function(first_data, "added_later"), "the edit in first")
            assert not _has_function(second_data, "added_later")
            assert manifest_checks == [manifest]

            _write_manifest(manifest, [(first, first_data)])
            _until(lambda: not watch_health_path(second).exists(), "second to stop")
            assert _watching(first)

            _write_manifest(manifest, [(first, first_data), (second, second_data)])
            _until(lambda: _watching(second), "second to start again")
            assert read_watch_health(second)["pid"] == os.getpid()
        finally:
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []
        assert not watch_health_path(first).exists()

    def test_shared_manifest_routes_edits_to_the_selected_checkout(self, tmp_path, monkeypatch):
        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        entries = [(tmp_path / name, tmp_path / "unused") for name in ("left", "right")]
        for repo, _ in entries:
            repo.mkdir()
            (repo / "app.py").write_text("def initial(): return 1\n", encoding="utf-8")
            cli_main_argv(["build", "--repo", str(repo)])
            with GraphStore(database, checkout=repo) as store:
                store.set_metadata("schema_version", "15")
        manifest = tmp_path / "shared.json"
        _write_manifest(manifest, entries)
        stop = threading.Event()
        failures: list[BaseException] = []
        opened: list[Path] = []
        watch = watch_set_module.watch

        def open_store(path: Path, *, checkout: Path) -> GraphStore:
            assert not WriteLock(path).acquire(), "shared migration escaped the writer lock"
            store = GraphStore(path, checkout=checkout)
            assert store.get_metadata("schema_version") == "16"
            opened.append(checkout)
            return store

        def watch_after_migration(repo, store, **kwargs):
            assert opened == [target for target, _ in entries]
            watch(repo, store, **kwargs)

        monkeypatch.setattr(watch_set_module, "GraphStore", open_store)
        monkeypatch.setattr(watch_set_module, "watch", watch_after_migration)

        def run() -> None:
            from code_review_graph.postprocessing import run_post_processing

            try:
                watch_set(manifest, stop_event=stop, on_files_updated=run_post_processing)
            except BaseException as failure:
                failures.append(failure)

        def names(repo: Path) -> set[str]:
            with GraphStore(database, checkout=repo, read_only=True) as store:
                return {node.name for node in store.get_all_nodes() if node.kind == "Function"}

        left, right = (repo for repo, _ in entries)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(left) and _watching(right), "shared manifest watchers")
            (left / "app.py").write_text("def changed_on_left(): return 2\n", encoding="utf-8")
            _until(lambda: names(left) == {"changed_on_left"}, "left checkout edit")
            assert names(right) == {"initial"}
            assert list(tmp_path.rglob("*.db")) == [database]
        finally:
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []

    def test_checkout_moving_during_seed_keeps_watching(self, tmp_path, monkeypatch):
        from code_review_graph.postprocessing import run_post_processing
        from code_review_graph.tools import build as build_module

        database = tmp_path / "shared.db"
        monkeypatch.setenv("CRG_SHARED_DB", str(database))
        primary = tmp_path / "primary"
        primary.mkdir()
        (primary / "app.py").write_text("def initial(): return 1\n", encoding="utf-8")
        for args in (
            ("init", "-q", "-b", "main"),
            ("-c", "user.name=t", "-c", "user.email=t@t", "add", "app.py"),
            ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"),
            ("worktree", "add", "-q", str(tmp_path / "lane")),
        ):
            subprocess.run(["git", *args], cwd=primary, check=True)
        lane = tmp_path / "lane"
        cli_main_argv(["build", "--repo", str(primary)])
        seed = build_module.seed_checkout
        seeded: list[Path] = []

        def move_checkout(store, **kwargs):
            result = seed(store, **kwargs)
            if result is not None and not seeded:
                seeded.append(store.checkout)
                (lane / "moved.py").write_text("def moved(): return 2\n", encoding="utf-8")
            return result

        monkeypatch.setattr(build_module, "seed_checkout", move_checkout)
        manifest = tmp_path / "seed.json"
        _write_manifest(manifest, [(lane, tmp_path / "unused")])
        stop = threading.Event()
        failures: list[BaseException] = []

        def run() -> None:
            try:
                watch_set(manifest, stop_event=stop, on_files_updated=run_post_processing)
            except BaseException as failure:
                failures.append(failure)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            _until(lambda: _watching(lane) or bool(failures), "the seeded lane")
            assert failures == []
            assert seeded == [lane.resolve()]
            with GraphStore(database, checkout=lane, read_only=True) as store:
                names = {node.name for node in store.get_all_nodes() if node.kind == "Function"}
            assert names == {"initial", "moved"}
        finally:
            stop.set()
            thread.join(timeout=_DEADLINE_SECONDS)
        assert not thread.is_alive()
        assert failures == []

    def test_unbuilt_graph_is_refused_before_watching(self, tmp_path):
        repo = tmp_path / "unbuilt"
        repo.mkdir()
        empty = tmp_path / "unbuilt-graph"
        empty.mkdir()
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, empty)])

        with pytest.raises(ValueError, match="build it before watching"):
            watch_set(manifest, stop_event=threading.Event())
        assert not watch_health_path(repo).exists()

    def test_duplicate_repository_is_refused(self, tmp_path):
        repo, data_dir = _repo(tmp_path, "dup")
        other = tmp_path / "other-graph"
        other.mkdir()
        (other / "graph.db").write_bytes((data_dir / "graph.db").read_bytes())
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, data_dir), (repo, other)])

        with pytest.raises(ValueError, match="duplicate repository"):
            load_manifest(manifest)


class TestWatchManifestCli:
    def test_manifest_rejects_repo_and_data_dir(self, tmp_path, capsys):
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [])
        with pytest.raises(SystemExit) as exited:
            cli_main_argv(["watch", "--manifest", str(manifest), "--repo", str(tmp_path)])
        assert exited.value.code == 2
        assert "drop --repo and --data-dir" in capsys.readouterr().err

    def test_failing_watcher_exits_one(self, tmp_path, capsys):
        repo, data_dir = _repo(tmp_path, "broken")
        # A graph whose file is not a database fails when the watcher opens it.
        (data_dir / "graph.db").write_bytes(b"not a sqlite database")
        manifest = tmp_path / "watch.json"
        _write_manifest(manifest, [(repo, data_dir)])
        with pytest.raises(SystemExit) as exited:
            cli_main_argv(["watch", "--manifest", str(manifest)])
        assert exited.value.code == 1
        errors = capsys.readouterr().err
        assert f"watch for {repo} failed" in errors
        assert "file is not a database" in errors


class TestQueuedWatcherLiveness:
    def test_dead_observer_while_queued_fails_the_watcher(self, tmp_path, monkeypatch):
        """A watcher waiting for another repository's build still dies loudly."""
        from watchdog.observers import Observer

        from code_review_graph.incremental import watch

        repo, data_dir = _repo(tmp_path, "queued")
        startup_lock = threading.Lock()
        observer = Observer()
        monkeypatch.setattr("watchdog.observers.Observer", lambda: observer)
        failures: list[BaseException] = []

        def run() -> None:
            with GraphStore(data_dir / "graph.db") as store:
                try:
                    watch(repo, store, startup_lock=startup_lock)
                except BaseException as failure:  # surfaced to the test thread
                    failures.append(failure)

        startup_lock.acquire()
        thread = threading.Thread(target=run, daemon=True)
        try:
            thread.start()
            _until(
                lambda: (read_watch_health(repo) or {}).get("phase") == "queued",
                "the watcher to queue",
            )
            _until(lambda: bool(observer.emitters), "the observer to schedule")
            # The dispatcher thread dying is a death no reschedule repairs.
            observer.stop()
            thread.join(timeout=_DEADLINE_SECONDS)
        finally:
            startup_lock.release()
        assert not thread.is_alive()
        assert len(failures) == 1
        assert isinstance(failures[0], RuntimeError)
        assert "stopped while queued" in str(failures[0])
