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
    HALF_OPEN → one success            → CLOSED
    HALF_OPEN → one failure            → OPEN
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

    @property
    def state(self) -> CBState:
        if self._state == CBState.OPEN:
            if time.monotonic() - self._last_failure_time >= self.recovery_timeout:
                return CBState.HALF_OPEN
        return self._state

    async def record_success(self) -> None:
        async with self._lock:
            if self._state in (CBState.HALF_OPEN, CBState.CLOSED):
                self._failure_count = 0
                if self._state != CBState.CLOSED:
                    logger.info("CB[%s]: HALF_OPEN → CLOSED (recovered)", self.name)
                self._state = CBState.CLOSED

    async def record_failure(self) -> None:
        async with self._lock:
            self._failure_count += 1
            self._last_failure_time = time.monotonic()

            if self._state == CBState.HALF_OPEN:
                self._state = CBState.OPEN
                logger.warning("CB[%s]: HALF_OPEN → OPEN (probe failed)", self.name)
            elif self._failure_count >= self.failure_threshold:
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
