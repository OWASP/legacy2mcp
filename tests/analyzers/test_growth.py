"""The check that the other tests use for time. The clock is fake."""

from __future__ import annotations

import gc

import pytest

from . import growth

ONE_ATTEMPT = [1000] * 8 + [8000]


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(growth, "process_time", lambda: now[0])
    return now


def check(clock, cost):
    runs = []

    def run(data):
        runs.append(len(data))
        clock[0] += cost(len(data), len(runs))

    growth.assert_linear(lambda n: "a" * n, run, 8000)
    return runs


@pytest.mark.parametrize("machine", [0.01, 1, 100])
def test_linear_time_passes_on_any_machine(clock, machine):
    assert check(clock, lambda n, _: machine * n / 1000) == ONE_ATTEMPT


@pytest.mark.parametrize("machine", [0.01, 1, 100])
def test_time_that_grows_with_the_square_fails_on_any_machine(clock, machine):
    with pytest.raises(AssertionError, match="the whole input took"):
        check(clock, lambda n, _: machine * (n / 1000) ** 2)


def test_one_slow_run_does_not_fail(clock):
    assert check(clock, lambda n, run: n / 1000 + (500 if run == 9 else 0)) == ONE_ATTEMPT * 2


def test_one_slow_part_hides_nothing(clock):
    with pytest.raises(AssertionError):
        check(clock, lambda n, run: (n / 1000) ** 2 + (10 if run == 1 else 0))


def test_a_run_too_short_to_measure_passes(clock):
    assert check(clock, lambda n, _: 0.04 if n == 8000 else 0) == ONE_ATTEMPT


def test_an_error_in_the_code_is_not_hidden(clock):
    def fail(n, run):
        raise ValueError("broken")

    with pytest.raises(ValueError, match="broken"):
        check(clock, fail)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("power", [1, 2])
def test_garbage_collection_is_off_only_while_measuring(clock, enabled, power):
    seen = []

    def cost(n, _):
        seen.append(gc.isenabled())
        return (n / 1000) ** power

    before = gc.isenabled()
    (gc.enable if enabled else gc.disable)()
    try:
        if power == 1:
            check(clock, cost)
        else:
            with pytest.raises(AssertionError):
                check(clock, cost)
        after = gc.isenabled()
    finally:
        (gc.enable if before else gc.disable)()
    assert not any(seen)
    assert after == enabled


def test_garbage_collection_is_back_on_after_an_error(clock):
    def fail(n, run):
        raise ValueError("broken")

    assert gc.isenabled()
    with pytest.raises(ValueError):
        check(clock, fail)
    assert gc.isenabled()
