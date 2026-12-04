"""Tests for the demo API circuit breaker (api/app/circuitbreaker.py).

The module is loaded from its file path (the API is not an installed package),
and its ``time`` reference is replaced with a fake clock for determinism.
"""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_PATH = Path(__file__).resolve().parents[1] / "api" / "app" / "circuitbreaker.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("demo_api_circuitbreaker", _PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


cbmod = _load()
CBState = cbmod.CBState


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    c = FakeClock()
    monkeypatch.setattr(cbmod, "time", c)
    return c


def _cb() -> "cbmod.CircuitBreaker":
    # Same values as the demo API's configured defaults.
    return cbmod.CircuitBreaker("postgres", failure_threshold=3, recovery_timeout=15.0)


def fail(cb, n: int = 1) -> None:
    for _ in range(n):
        asyncio.run(cb.record_failure())


def succeed(cb) -> None:
    asyncio.run(cb.record_success())


# ── closed → open ────────────────────────────────────────────

def test_closed_to_open_after_threshold(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 2)
    assert cb.state == CBState.CLOSED and cb.is_call_allowed()
    fail(cb)
    assert cb.state == CBState.OPEN and not cb.is_call_allowed()
    assert cb.status()["failure_count"] == 3


def test_success_while_closed_resets_consecutive_failures(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 2)
    succeed(cb)
    assert cb.status()["failure_count"] == 0
    fail(cb, 2)
    assert cb.state == CBState.CLOSED            # threshold counts consecutive failures


# ── open → half_open ─────────────────────────────────────────

def test_open_to_half_open_after_recovery_timeout(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 3)
    clock.now += 14.9
    assert cb.state == CBState.OPEN and not cb.is_call_allowed()
    clock.now += 0.1
    assert cb.state == CBState.HALF_OPEN and cb.is_call_allowed()
    assert cb.status()["state"] == "half_open"


def test_reading_state_does_not_mutate_it(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 3)
    clock.now += 20
    assert cb.state == CBState.HALF_OPEN
    assert cb._state == CBState.OPEN             # committed only by record_* under the lock


# ── half_open → closed (the reported bug) ────────────────────

def test_half_open_success_closes_and_resets_failure_count(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 3)
    clock.now += 15
    assert cb.state == CBState.HALF_OPEN
    succeed(cb)
    assert cb.state == CBState.CLOSED            # before the fix: stuck at half_open
    assert cb.status()["failure_count"] == 0     # before the fix: stayed at 3
    assert cb.status() == {"state": "closed", "failure_count": 0,
                           "failure_threshold": 3, "recovery_timeout": 15.0}


def test_after_closing_threshold_applies_from_zero_again(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 3)
    clock.now += 15
    succeed(cb)
    fail(cb)
    assert cb.state == CBState.CLOSED            # before the fix: one failure re-opened it
    fail(cb, 2)
    assert cb.state == CBState.OPEN


# ── half_open → open & timeout restart ───────────────────────

def test_half_open_failure_reopens(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 3)
    clock.now += 15
    fail(cb)
    assert cb.state == CBState.OPEN and not cb.is_call_allowed()


def test_recovery_timeout_restarts_after_reopening(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 3)                                   # opened at t=0
    clock.now += 20
    fail(cb)                                      # half_open trial fails at t=20 → open
    clock.now += 14.9                             # t=34.9: 15s since reopening not yet elapsed
    assert cb.state == CBState.OPEN
    clock.now += 0.1                              # t=35
    assert cb.state == CBState.HALF_OPEN
    succeed(cb)
    assert cb.state == CBState.CLOSED and cb.status()["failure_count"] == 0


# ── actively open breaker ────────────────────────────────────

def test_success_does_not_close_actively_open_breaker(clock: FakeClock) -> None:
    cb = _cb()
    fail(cb, 3)
    clock.now += 5
    succeed(cb)                                   # e.g. a request started before the breaker opened
    assert cb.state == CBState.OPEN and not cb.is_call_allowed()
    assert cb.status()["failure_count"] == 3
    clock.now += 10                               # timeout still measured from the last failure
    assert cb.state == CBState.HALF_OPEN


def test_late_failure_while_open_extends_open_period(clock: FakeClock) -> None:
    """Existing behaviour preserved: any recorded failure restarts the timeout."""
    cb = _cb()
    fail(cb, 3)
    clock.now += 10
    fail(cb)
    clock.now += 10                               # 20s after opening, 10s after the late failure
    assert cb.state == CBState.OPEN


# ── concurrency ──────────────────────────────────────────────

def test_concurrent_successes_in_half_open_close_once(clock: FakeClock, caplog) -> None:
    cb = _cb()
    fail(cb, 3)
    clock.now += 15

    async def burst() -> None:
        await asyncio.gather(*(cb.record_success() for _ in range(50)))

    with caplog.at_level("INFO", logger="api.circuitbreaker"):
        asyncio.run(burst())
    assert cb.state == CBState.CLOSED and cb.status()["failure_count"] == 0
    assert sum("HALF_OPEN → CLOSED" in r.getMessage() for r in caplog.records) == 1
    assert sum("OPEN → HALF_OPEN" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("order,expected_state,expected_count", [
    (("failure", "success"), CBState.OPEN, 4),     # trial failed → reopened; late success ignored
    (("success", "failure"), CBState.CLOSED, 1),   # closed first; failure counts from zero
])
def test_concurrent_mixed_outcomes_apply_in_lock_order(
    clock: FakeClock, order: tuple[str, str], expected_state: "CBState", expected_count: int,
) -> None:
    cb = _cb()
    fail(cb, 3)
    clock.now += 15
    calls = {"failure": cb.record_failure, "success": cb.record_success}

    async def race() -> None:
        await asyncio.gather(*(calls[o]() for o in order))

    asyncio.run(race())
    assert cb._state == expected_state and cb.state == expected_state
    assert cb.status()["failure_count"] == expected_count
