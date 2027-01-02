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


def _drain(items: list[int]) -> int:
    """Takes time with the square of the number of items, but only on the first run."""
    done = _count(len(items) ** 2)
    items.clear()
    return done


def test_work_that_has_less_to_do_on_a_later_run_fails():
    with pytest.raises(AssertionError, match="run 2 gave another answer than run 1"):
        assert_time_grows_with_size(_drain, [0] * 300, [0] * 2_400, times=8)
    assert gc.isenabled()


def test_reset_puts_the_input_back_before_each_run():
    with pytest.raises(AssertionError, match="does not grow in line with the size"):
        assert_time_grows_with_size(
            lambda given: _drain(given[1]), (300, []), (2_400, []), times=8,
            reset=lambda given: given[1].extend([0] * given[0]),
        )
