"""The time-growth check passes work in line with its input and fails quadratic work."""

from __future__ import annotations

import gc

import pytest

from tests.growth import assert_time_grows_with_size


def _count(steps: int) -> int:
    done = 0
    for _ in range(steps):
        done += 1
    return done


def test_work_in_line_with_the_input_passes_and_returns_its_answers():
    answers = assert_time_grows_with_size(_count, 100_000, 800_000, times=8)

    assert answers == (100_000, 800_000)
    assert gc.isenabled()


def test_work_that_grows_with_the_square_of_the_input_fails():
    with pytest.raises(AssertionError, match="does not grow in line with the size"):
        assert_time_grows_with_size(lambda n: _count(n * n), 300, 2_400, times=8)
    assert gc.isenabled()
