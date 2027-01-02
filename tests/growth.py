"""Check how the time of a piece of work grows with its input.

A test that must finish inside a second or two fails on a slow or busy machine
and still passes when slow code runs on a fast one. ``assert_time_grows_with_size``
runs the same work on a small and a large input instead, so the machine's speed
cancels out: work that reads its input once takes N times as long on N times the
input, and work that goes over it again for every item takes N squared.
"""

from __future__ import annotations

import gc
import sys
import time
from collections.abc import Callable
from typing import TypeVar

Input = TypeVar("Input")
Answer = TypeVar("Answer")

RUNS = 3

# Below this many seconds the clock and the caches decide the time, not the work.
NOISE = 0.001

# CPU time of this thread, so waiting for a busy machine does not count.
# Windows counts it in steps of 16 ms, too coarse for the small input.
_clock = time.perf_counter if sys.platform == "win32" else time.thread_time


def assert_time_grows_with_size(
    work: Callable[[Input], Answer], small: Input, large: Input, *, times: int,
    reset: Callable[[Input], object] | None = None,
) -> tuple[Answer, Answer]:
    """Fail when *large*, *times* the size of *small*, takes far more than *times* as long.

    The limit is halfway, on a log scale, between growth in line with the size
    and growth with its square. Each input runs three times and the best time
    counts. Returns the two answers, so that the caller can check them too.

    Work that changes its input finds less to do on the next run, and the best
    time would hide the first. *reset* puts the input back before each run and
    is not timed. Every run must give the same answer.
    """
    best = [float("inf"), float("inf")]
    answers: list[Answer] = []
    collecting = gc.isenabled()
    gc.collect()
    # A collection walks every object the test run holds, not only this work's.
    gc.disable()
    try:
        for run in range(1, RUNS + 1):
            for index, given in enumerate((small, large)):
                if reset is not None:
                    reset(given)
                started = _clock()
                answer = work(given)
                best[index] = min(best[index], _clock() - started)
                if run == 1:
                    answers.append(answer)
                assert answer == answers[index], (
                    f"run {run} gave another answer than run 1: "
                    "put the input back with reset, so that each run does the same work"
                )
    finally:
        if collecting:
            gc.enable()
    limit = max(best[0], NOISE) * times**1.5
    assert best[1] <= limit, (
        f"{times} times the input took {best[1]:.4f} s after {best[0]:.4f} s: "
        f"more than {limit:.4f} s means the time does not grow in line with the size"
    )
    return answers[0], answers[1]
