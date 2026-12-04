"""Lightweight async circuit breaker. No external dependencies."""
from __future__ import annotations

import asyncio
import logging
import time
from enum import Enum
from typing import Any

logger = logging.getLogger("api.circuitbreaker")


class CBState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """
    Simple circuit breaker for async calls.

    CLOSED  → failures reach threshold → OPEN
    OPEN    → after recovery_timeout   → HALF_OPEN
    HALF_OPEN → one success            → CLOSED (failure_count reset to 0)
    HALF_OPEN → one failure            → OPEN   (recovery timeout restarts)

    The OPEN → HALF_OPEN transition is time-based. Readers (``state``,
    ``is_call_allowed``, ``status``) derive it without mutating anything; the
    recording methods first *commit* it to the stored state under the lock, so
    a success or failure is always applied to the state the caller observed.
    A success recorded while the breaker is still within its open period (e.g.
    a request that started before the breaker opened) does not close it.
    """

    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        recovery_timeout: float = 15.0,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self._state = CBState.CLOSED
        self._failure_count = 0
        self._last_failure_time: float = 0.0
        self._lock = asyncio.Lock()

    def _recovery_elapsed(self) -> bool:
        return time.monotonic() - self._last_failure_time >= self.recovery_timeout

    @property
    def state(self) -> CBState:
        """Effective state (read-only: never mutates the stored state)."""
        if self._state == CBState.OPEN and self._recovery_elapsed():
            return CBState.HALF_OPEN
        return self._state

    def _commit_half_open(self) -> None:
        """Persist an elapsed OPEN period as HALF_OPEN. Caller must hold the lock."""
        if self._state == CBState.OPEN and self._recovery_elapsed():
            self._state = CBState.HALF_OPEN
            logger.info("CB[%s]: OPEN → HALF_OPEN (recovery timeout %.1fs elapsed)",
                        self.name, self.recovery_timeout)

    async def record_success(self) -> None:
        async with self._lock:
            self._commit_half_open()
            if self._state == CBState.OPEN:
                # Still inside the open period: a late success from a request that
                # started before the breaker opened must not close it.
                return
            if self._state == CBState.HALF_OPEN:
                logger.info("CB[%s]: HALF_OPEN → CLOSED (recovered)", self.name)
            self._state = CBState.CLOSED
            self._failure_count = 0

    async def record_failure(self) -> None:
        async with self._lock:
            self._commit_half_open()
            self._failure_count += 1
            self._last_failure_time = time.monotonic()  # (re)starts the recovery timeout

            if self._state == CBState.HALF_OPEN:
                self._state = CBState.OPEN
                logger.warning("CB[%s]: HALF_OPEN → OPEN (probe failed)", self.name)
            elif self._state == CBState.CLOSED and self._failure_count >= self.failure_threshold:
                self._state = CBState.OPEN
                logger.warning(
                    "CB[%s]: CLOSED → OPEN (failures=%d >= threshold=%d)",
                    self.name, self._failure_count, self.failure_threshold,
                )

    def is_call_allowed(self) -> bool:
        s = self.state
        if s == CBState.CLOSED:
            return True
        if s == CBState.HALF_OPEN:
            return True
        return False

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "failure_count": self._failure_count,
            "failure_threshold": self.failure_threshold,
            "recovery_timeout": self.recovery_timeout,
        }
