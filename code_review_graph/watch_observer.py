"""The watchdog observer that crg's watchers run on."""

from __future__ import annotations

import threading
from typing import Any

_WINDOWS_EMITTER_MODULE = "watchdog.observers.read_directory_changes"


def make_observer() -> Any:
    """Return a watchdog ``Observer`` that closes each Windows folder handle once.

    watchdog's Windows emitter closes its folder handle on every ``stop`` and
    keeps the old number. When the watched folder is deleted the emitter stops
    itself, and ``unschedule`` stops it again. By then Windows may have given
    that number to a file another thread opened, such as the graph database,
    and the second close would shut that file. Other observers are returned as
    they are.
    """
    from watchdog.observers import Observer

    observer: Any = Observer()
    emitter_class = getattr(observer, "_emitter_class", None)
    if getattr(emitter_class, "__module__", None) == _WINDOWS_EMITTER_MODULE:
        observer._emitter_class = _closing_once(emitter_class)
    return observer


def _closing_once(emitter_class: Any) -> Any:
    """Subclass *emitter_class* so only the first stop after a start closes the handle.

    The handle's own attribute is not used: watchdog has renamed it.
    """

    class ClosesOnceEmitter(emitter_class):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            # Not watchdog's own ``_lock``: it is held when the emitter stops itself.
            self._crg_handle_lock = threading.Lock()
            self._crg_handle_open = False

        def on_thread_start(self) -> None:
            with self._crg_handle_lock:
                super().on_thread_start()
                self._crg_handle_open = True

        def on_thread_stop(self) -> None:
            with self._crg_handle_lock:
                was_open, self._crg_handle_open = self._crg_handle_open, False
            if was_open:
                super().on_thread_stop()

    return ClosesOnceEmitter
