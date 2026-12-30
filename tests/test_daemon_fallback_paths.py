"""What the watch daemon does when its usual way is shut (#PRNUM).

Without watchdog it looks at the time stamp of its config file. When another
daemon holds the lock it stops and says who that is. When it goes to the
background it forks twice, lets go of the terminal and writes its log to a
file. The system calls are replaced here, and no test sleeps.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from code_review_graph import daemon as daemon_module
from code_review_graph import daemon_cli
from code_review_graph.daemon import (
    ConfigWatcher,
    DaemonAlreadyRunningError,
    DaemonConfig,
    WatchDaemon,
    WatchRepo,
)

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no fork or flock")


# -- looking at the config file without watchdog ------------------------------


class Turns(threading.Event):
    """A stop event whose waits take no time.

    Each wait plays the next of *turns*, and the one after the last stops the
    loop, so the loop makes a known number of looks at the file.
    """

    def __init__(self, turns: list[Callable[[], object]]) -> None:
        super().__init__()
        self.turns = turns
        self.waits: list[float | None] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout)
        if self.turns:
            self.turns.pop(0)()
        else:
            self.set()
        return self.is_set()


@pytest.fixture
def no_watchdog(monkeypatch):
    monkeypatch.setitem(sys.modules, "watchdog.events", None)


class ConfigFile:
    """A config file whose every save has a later time stamp than the last."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.saved_at = 1_000_000

    def save(self, text: str = "") -> None:
        self.path.write_text(text, encoding="utf-8")
        self.saved_at += 10
        os.utime(self.path, (self.saved_at, self.saved_at))

    def delete(self) -> None:
        self.path.unlink()


@pytest.fixture
def config_file(tmp_path):
    return ConfigFile(tmp_path / "watch.toml")


def _nothing() -> None:
    """A turn in which nobody touches the file."""


def _poll(config_file: ConfigFile, turns: list[Callable[[], object]], callback) -> ConfigWatcher:
    """Run the watcher's thread through *turns* and to its end."""
    watcher = ConfigWatcher(config_file.path, callback, poll_interval=7)
    watcher._stop_event = Turns(turns)
    watcher.start()
    assert watcher._observer is None
    thread = watcher._poll_thread
    assert thread is not None and thread.daemon
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert watcher._stop_event.waits == [7] * len(watcher._stop_event.waits)
    return watcher


def test_only_a_saved_config_is_read_again(no_watchdog, config_file, caplog):
    caplog.set_level(logging.INFO)
    config_file.save()
    seen: list[float] = []
    _poll(
        config_file, [_nothing, config_file.save, _nothing, _nothing, config_file.save],
        lambda: seen.append(config_file.path.stat().st_mtime),
    )
    assert seen == [1_000_020, 1_000_030]
    assert "watchdog not available" in caplog.text


def test_a_config_that_comes_and_goes_is_read_when_it_is_there(no_watchdog, config_file):
    seen: list[float] = []
    _poll(
        config_file,
        [_nothing, config_file.save, config_file.delete, _nothing, config_file.save],
        lambda: seen.append(config_file.saved_at),
    )
    assert seen == [1_000_010, 1_000_020]


def test_a_config_that_cannot_be_looked_at_is_tried_again(no_watchdog, config_file, monkeypatch):
    config_file.save()
    real, refused = Path.stat, []

    def stat(path, **options):
        if path == config_file.path and refused == ["next"]:
            refused.append("done")
            raise PermissionError("not now")
        return real(path, **options)

    def save_out_of_reach() -> None:
        config_file.save()
        refused.append("next")

    monkeypatch.setattr(Path, "stat", stat)
    seen: list[int] = []
    _poll(config_file, [save_out_of_reach, _nothing, _nothing], lambda: seen.append(1))

    assert refused == ["next", "done"]
    assert seen == [1]


def test_a_failed_reload_does_not_end_the_looking(no_watchdog, config_file, caplog):
    config_file.save()
    seen: list[int] = []

    def reload() -> None:
        seen.append(1)
        if len(seen) == 1:
            raise RuntimeError("half a config")

    _poll(config_file, [config_file.save, config_file.save], reload)

    assert len(seen) == 2
    assert "Error during config-change reconciliation" in caplog.text
    assert "half a config" in caplog.text


def test_stop_ends_the_thread_that_looks(no_watchdog, config_file):
    config_file.save()
    watcher = ConfigWatcher(config_file.path, lambda: None, poll_interval=3600)
    watcher.start()
    thread = watcher._poll_thread
    assert thread is not None and thread.is_alive()

    # The thread is in an hour's wait; stop() must not sit it out.
    watcher.stop()

    assert not thread.is_alive()
    assert watcher._poll_thread is None


def test_a_repository_added_to_the_config_gets_its_watcher(
    no_watchdog, config_file, tmp_path, monkeypatch,
):
    """From the saved file to the watcher; a file it cannot read changes nothing."""
    names = ("one", "two")
    for name in names:
        (tmp_path / name / ".git").mkdir(parents=True)
        graph = tmp_path / name / ".code-review-graph" / "graph.db"
        graph.parent.mkdir()
        graph.touch()

    def text(*repos: str) -> str:
        head = f'[daemon]\nlog_dir = "{(tmp_path / "logs").as_posix()}"\npoll_interval = 7\n'
        return head + "".join(
            f'[[repos]]\npath = "{(tmp_path / name).as_posix()}"\nalias = "{name}"\n'
            for name in repos
        )

    config_file.save(text("one"))
    daemon = WatchDaemon(config_path=config_file.path)
    daemon._current_repos = {repo.alias: repo for repo in daemon._config.repos}
    started: list[str] = []
    monkeypatch.setattr(daemon, "_start_watcher", lambda repo: started.append(repo.alias))
    real = daemon_module.ConfigWatcher
    watchers: list[ConfigWatcher] = []

    def watcher(**options):
        made = real(**options)
        made._stop_event = Turns([
            lambda: config_file.save("[[repos"),
            lambda: started.append("nothing yet"),
            lambda: config_file.save(text(*names)),
        ])
        watchers.append(made)
        return made

    monkeypatch.setattr(daemon_module, "ConfigWatcher", watcher)
    daemon.start_config_watcher()
    watchers[0]._poll_thread.join(timeout=30)
    daemon.stop_config_watcher()

    assert started == ["nothing yet", "two"]
    assert sorted(daemon._current_repos) == ["one", "two"]
    assert daemon._current_repos["two"] == WatchRepo(str(tmp_path / "two"), "two")


# -- a lock another daemon holds ----------------------------------------------


@pytest.fixture
def held_lock():
    """Hold the daemon lock as another process does: through its own handle."""
    import fcntl

    path = daemon_module.daemon_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield handle


@pytest.fixture(autouse=True)
def let_go_of_the_lock():
    yield
    daemon_module.clear_pid()


@posix_only
@pytest.mark.parametrize(("label", "pid", "holder"), [
    ("4321\n", 4321, "PID 4321"),
    (None, None, "an unrecorded PID"),
    ("not a number", None, "an unrecorded PID"),
])
def test_a_held_lock_is_refused_by_the_name_of_its_holder(held_lock, label, pid, holder):
    pid_file = daemon_module.default_pid_path()
    if label is not None:
        pid_file.write_text(label, encoding="utf-8")

    with pytest.raises(DaemonAlreadyRunningError) as refused:
        daemon_module.write_pid()

    lock = daemon_module.daemon_lock_path()
    assert str(refused.value) == f"another code-review-graph daemon ({holder}) holds {lock}"
    assert (refused.value.pid, refused.value.lock_path) == (pid, lock)
    # The other daemon's label is as it wrote it.
    assert (pid_file.read_text(encoding="utf-8") if pid_file.exists() else None) == label
    assert daemon_module.daemon_lock_held() is True


@posix_only
def test_the_lock_can_be_taken_once_its_holder_is_gone(held_lock):
    assert daemon_module.acquire_daemon_lock() is False
    held_lock.close()

    assert daemon_module.daemon_lock_held() is False
    daemon_module.write_pid()

    assert daemon_module.read_pid() == os.getpid()
    assert daemon_module.daemon_lock_held() is True
    # Asking again is not a second daemon.
    assert daemon_module.acquire_daemon_lock() is True
    daemon_module.clear_pid()
    assert daemon_module.daemon_lock_held() is False


@posix_only
@pytest.mark.parametrize("foreground", [True, False])
def test_start_stops_at_a_held_lock_before_it_does_anything(
    held_lock, monkeypatch, capsys, foreground,
):
    """The holder has forked and has no PID file yet, so only the lock tells."""
    def never(*args, **options):
        raise AssertionError("a second daemon went on")

    monkeypatch.setattr(daemon_module, "reap_orphaned_watchers", never)
    monkeypatch.setattr(daemon_module, "WatchDaemon", never)
    with pytest.raises(SystemExit) as stopped:
        daemon_cli._handle_start(argparse.Namespace(foreground=foreground))

    assert stopped.value.code == 1
    assert capsys.readouterr().out == (
        "Error: Daemon is already running: another code-review-graph daemon "
        f"(an unrecorded PID) holds {daemon_module.daemon_lock_path()}.\n"
    )
    assert not daemon_module.default_pid_path().exists()


def test_without_file_locks_no_start_is_refused(monkeypatch):
    """As on Windows, where the command line tells whose process it is."""
    monkeypatch.setattr(daemon_module, "_flock_supported", lambda: False)
    daemon_module.write_pid()
    assert daemon_module.read_pid() == os.getpid()
    assert not daemon_module.daemon_lock_path().exists()


# -- going to the background --------------------------------------------------


class System:
    """The ``os`` module, with the calls that would leave the test replaced.

    *forks* is what each fork returns: 0 in the child, its PID in the parent.
    *opened* is the number each opened file gets.
    """

    def __init__(self, calls: list, forks: list[int], opened: list[int]) -> None:
        self.calls = calls
        self.forks = forks
        self.opened = opened

    def __getattr__(self, name: str):
        return getattr(os, name)

    def fork(self) -> int:
        self.calls.append("fork")
        return self.forks.pop(0)

    def setsid(self) -> None:
        self.calls.append("setsid")

    def open(self, path: str, flags: int, mode: int = 0o777) -> int:
        self.calls.append(("open", path, flags, mode))
        return self.opened.pop(0)

    def dup2(self, source: int, target: int) -> None:
        self.calls.append(("dup2", source, target))

    def close(self, number: int) -> None:
        self.calls.append(("close", number))


class Background(SimpleNamespace):
    daemon: WatchDaemon
    calls: list
    handlers: dict
    log: str


@pytest.fixture
def background(tmp_path, monkeypatch):
    """A daemon that has the lock, in a process whose system calls are recorded."""
    def make(forks: list[int], opened: list[int] | None = None) -> Background:
        calls: list = []
        handlers: dict = {}
        for number, name in enumerate(("stdin", "stdout", "stderr")):
            stream = SimpleNamespace(
                fileno=lambda number=number: number, write=lambda text: len(text),
                flush=lambda name=name: calls.append(("flush", name)),
            )
            monkeypatch.setattr(daemon_module.sys, name, stream)
        monkeypatch.setattr(daemon_module, "os", System(calls, forks, opened or [90, 91]))
        monkeypatch.setattr(daemon_module.signal, "signal", handlers.__setitem__)
        logs = tmp_path / "state" / "logs"
        config = DaemonConfig(log_dir=logs)
        daemon_module.claim_daemon_lock()
        return Background(
            daemon=WatchDaemon(config=config), calls=calls, handlers=handlers,
            log=str(logs / "daemon.log"),
        )
    return make


@posix_only
@pytest.mark.parametrize(("forks", "calls"), [
    ([4321], ["fork"]),
    ([0, 4322], ["fork", "setsid", "fork"]),
], ids=["the first process", "its child"])
def test_the_processes_on_the_way_exit_and_leave_nothing(background, forks, calls):
    made = background(forks)
    with pytest.raises(SystemExit) as stopped:
        made.daemon.daemonize()

    assert stopped.value.code == 0
    assert made.calls == calls
    # The PID file must name the last process, so these may not write one.
    assert not daemon_module.default_pid_path().exists()
    assert made.handlers == {}


@posix_only
def test_the_last_process_lets_go_of_the_terminal(background):
    made = background([0, 0])
    made.daemon.daemonize()

    assert made.calls == [
        "fork", "setsid", "fork",
        # What was printed so far still goes to the terminal, once.
        ("flush", "stdout"), ("flush", "stderr"),
        ("open", made.log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644),
        ("dup2", 90, 1), ("dup2", 90, 2),
        ("open", os.devnull, os.O_RDONLY, 0o777), ("dup2", 91, 0),
        ("close", 91), ("close", 90),
    ]
    assert Path(made.log).parent.is_dir()
    assert daemon_module.read_pid() == os.getpid()
    assert daemon_module.is_daemon_running() is True
    assert set(made.handlers) == {signal.SIGTERM, signal.SIGHUP}


@posix_only
def test_a_log_that_took_the_place_of_a_closed_stream_stays_open(background):
    """Started with no stderr, the log file itself is number 2."""
    made = background([0, 0], opened=[2, 91])
    made.daemon.daemonize()
    assert [call for call in made.calls if call[0] == "close"] == [("close", 91)]


def test_windows_stays_in_the_foreground(background, monkeypatch, caplog):
    made = background([])
    with monkeypatch.context() as patch:
        patch.setattr(daemon_module.sys, "platform", "win32")
        made.daemon.daemonize()

    assert made.calls == []
    assert "Forking is not supported on Windows" in caplog.text
    assert daemon_module.read_pid() == os.getpid()
    assert set(made.handlers) == {signal.SIGTERM}


@posix_only
@pytest.mark.parametrize("name", ["SIGTERM", "SIGHUP"])
def test_a_signal_stops_the_daemon_and_frees_its_lock(background, name):
    made = background([0, 0])
    made.daemon.daemonize()
    number = getattr(signal, name)

    with pytest.raises(SystemExit) as stopped:
        made.handlers[number](number, None)

    assert stopped.value.code == 0
    assert not daemon_module.default_pid_path().exists()
    assert daemon_module.daemon_lock_held() is False


def test_ctrl_c_stops_the_daemon_in_the_foreground(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO)
    daemon = WatchDaemon(config=DaemonConfig(log_dir=tmp_path))
    daemon_module.write_pid()
    seconds: list[float] = []

    def sleep(length: float) -> None:
        seconds.append(length)
        if len(seconds) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(daemon_module, "time", SimpleNamespace(sleep=sleep))
    daemon.run_forever()

    assert seconds == [1, 1, 1]
    assert not daemon_module.default_pid_path().exists()
    assert "Keyboard interrupt" in caplog.text
