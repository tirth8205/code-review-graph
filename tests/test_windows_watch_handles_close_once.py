"""A folder watch on Windows closes its folder handle once, and nobody else's.

watchdog's Windows emitter closes its handle on every ``stop()`` and keeps the
old number. When a watched folder is deleted the emitter stops itself, and
``unschedule`` then stops it again. Windows may already have given that number
to a file another thread opened, so the second close shut that file: a write to
it failed with "Bad file descriptor". PR #1406.

Most tests here run watchdog's own emitter code on every system, with stand-ins
for the few Windows calls it makes. The emitter thread is never started in
them: watchdog 4.0.0 cannot start one on Python 3.13.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import watchdog.observers
from watchdog.events import FileSystemEventHandler
from watchdog.observers.polling import PollingEmitter, PollingObserver

from code_review_graph.daemon import ConfigWatcher
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import watch
from code_review_graph.watch_observer import make_observer

_EMITTER_MODULE = "watchdog.observers.read_directory_changes"

_FOLDER_DELETED = SimpleNamespace(
    src_path=".",
    is_renamed_old=False,
    is_renamed_new=False,
    is_modified=False,
    is_added=False,
    is_removed=False,
    is_removed_self=True,
)


class _Handles:
    """The process's open handles; a freed number goes to the next one opened."""

    def __init__(self) -> None:
        self.open_now: dict[int, str] = {}
        self.closed: list[int] = []

    def open(self, name: str) -> int:
        number = next(n for n in range(4, 4000, 4) if n not in self.open_now)
        self.open_now[number] = name
        return number

    def close(self, number: int) -> None:
        self.closed.append(number)
        time.sleep(0.01)  # let the other threads in
        self.open_now.pop(number, None)


@pytest.fixture
def handles() -> _Handles:
    return _Handles()


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch, handles: _Handles) -> ModuleType:
    """watchdog's Windows emitter module, on *handles*, as this system's observer."""
    winapi: Any = ModuleType("watchdog.observers.winapi")
    winapi.get_directory_handle = handles.open
    winapi.close_directory_handle = handles.close
    winapi.read_events = lambda *_args, **_kwargs: [_FOLDER_DELETED]
    spec = importlib.util.find_spec(_EMITTER_MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as patched:
        patched.setitem(sys.modules, "watchdog.observers.winapi", winapi)
        patched.setattr(sys, "platform", "win32")  # watchdog 4 asserts it
        spec.loader.exec_module(module)
    monkeypatch.setattr(watchdog.observers, "Observer", module.WindowsApiObserver)
    return module


def _open_watch(folder: str) -> tuple[Any, Any, Any]:
    """An observer, its watch on *folder*, and the emitter with its handle open."""
    observer = make_observer()
    scheduled = observer.schedule(FileSystemEventHandler(), folder, recursive=True)
    (emitter,) = observer.emitters
    emitter.on_thread_start()
    return observer, scheduled, emitter


def test_a_file_given_the_freed_number_stays_open(windows, handles):
    observer, scheduled, emitter = _open_watch("src")
    (number,) = handles.open_now

    emitter.queue_events(1)  # the folder is deleted, so the emitter stops itself
    assert not emitter.should_keep_running()
    assert handles.open("graph.db") == number  # canary: the number is used again

    observer.unschedule(scheduled)

    assert handles.open_now == {number: "graph.db"}
    assert handles.closed == [number]


def test_stops_from_many_threads_close_the_folder_once(windows, handles):
    _observer, _scheduled, emitter = _open_watch("src")
    (number,) = handles.open_now
    together = threading.Barrier(8)
    is_open = vars(emitter).pop("_crg_handle_open")

    class SlowToAnswer(type(emitter)):
        """Without the lock, every thread reads "open" before one can clear it."""

        @property
        def _crg_handle_open(self) -> bool:
            answer = is_open
            time.sleep(0.05)
            return answer

        @_crg_handle_open.setter
        def _crg_handle_open(self, value: bool) -> None:
            nonlocal is_open
            is_open = value

    emitter.__class__ = SlowToAnswer

    def stop() -> None:
        together.wait(timeout=10)
        emitter.stop()

    threads = [threading.Thread(target=stop) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert handles.closed == [number]
    assert handles.open_now == {}


def test_letting_a_live_watch_go_closes_its_folder(windows, handles):
    observer, scheduled, _emitter = _open_watch("src")
    (number,) = handles.open_now

    observer.unschedule(scheduled)

    assert handles.closed == [number]
    assert handles.open_now == {}


def test_a_folder_that_would_not_open_closes_nothing(windows, handles, monkeypatch):
    def refuse(_path: str) -> int:
        raise OSError("no such folder")

    monkeypatch.setattr(windows, "get_directory_handle", refuse)
    with pytest.raises(OSError, match="no such folder"):
        _open_watch("gone")
    observer = make_observer()
    scheduled = observer.schedule(FileSystemEventHandler(), "gone", recursive=True)
    observer.unschedule(scheduled)

    assert handles.closed == []


class _ScheduledError(Exception):
    """Raised with the emitter class at the first watch, to end the caller there."""


@pytest.mark.parametrize("caller", ["watch", "config-watcher"])
def test_every_watcher_uses_the_safe_emitter(windows, monkeypatch, tmp_path, caller):
    class Stop(windows.WindowsApiObserver):
        def schedule(self, *_args: Any, **_kwargs: Any) -> Any:
            raise _ScheduledError(self._emitter_class)

    monkeypatch.setattr(watchdog.observers, "Observer", Stop)
    with pytest.raises(_ScheduledError) as stopped:
        if caller == "watch":
            with GraphStore(tmp_path / "graph.db") as store:
                watch(tmp_path, store)
        else:
            ConfigWatcher(tmp_path / "watch.toml", lambda: None).start()

    (used,) = stopped.value.args
    assert issubclass(used, windows.WindowsApiEmitter)
    assert used is not windows.WindowsApiEmitter


def test_the_polling_observer_is_left_alone(monkeypatch):
    monkeypatch.setattr(watchdog.observers, "Observer", PollingObserver)
    observer = make_observer()

    assert type(observer) is PollingObserver
    assert observer._emitter_class is PollingEmitter


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has its own emitter")
def test_the_native_observer_is_left_alone_off_windows():
    plain = watchdog.observers.Observer()
    observer = make_observer()

    assert type(observer) is type(plain)
    assert observer._emitter_class is plain._emitter_class


@pytest.mark.skipif(sys.platform != "win32", reason="the real Windows calls")
def test_a_deleted_folder_is_closed_once_on_windows(tmp_path, monkeypatch):
    from watchdog.observers import read_directory_changes as real

    opened: list[Any] = []
    closed: list[Any] = []
    real_open, real_close = real.get_directory_handle, real.close_directory_handle

    def open_folder(path: str) -> Any:
        opened.append(real_open(path))
        return opened[-1]

    def close_folder(handle: Any) -> None:
        closed.append(handle)
        real_close(handle)

    monkeypatch.setattr(real, "get_directory_handle", open_folder)
    monkeypatch.setattr(real, "close_directory_handle", close_folder)
    folder = tmp_path / "src"
    folder.mkdir()
    observer = make_observer()
    observer.start()
    try:
        scheduled = observer.schedule(FileSystemEventHandler(), str(folder), recursive=True)
        (emitter,) = observer.emitters
        shutil.rmtree(folder)
        emitter.join(timeout=20)
        assert not emitter.is_alive(), "the emitter never saw its folder go"
        assert closed == opened  # canary: it stopped itself
        observer.unschedule(scheduled)
    finally:
        observer.stop()
        observer.join(timeout=20)

    assert len(opened) == 1
    assert closed == opened
