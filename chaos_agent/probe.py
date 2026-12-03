"""Active application probing — exercise real API read/write paths.

Unlike the passive ``/health`` check, a probe performs an actual write (PUT)
followed by a read (GET) through the application under test, recording one
structured observation per HTTP request.

Probes never raise on network or HTTP failures: every outcome (success, HTTP
error, connection error, timeout, invalid response) is captured as an
observation so the executor can keep going.
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger("chaos_agent.probe")

# target_service → API path prefix
PROBE_ENDPOINTS: dict[str, str] = {
    "redis": "/kv",
    "postgres": "/db",
}

DEFAULT_API_BASE_URL = "http://localhost:8081"
DEFAULT_PROBE_TIMEOUT_SECONDS = 10.0
PROBE_KEY_PREFIX = "chaosprobe"
_MAX_ERROR_LEN = 300


class ProbeObservation(BaseModel):
    """Result of a single probe HTTP request."""
    method: str
    target_service: str
    endpoint: str
    key: str
    success: bool
    status_code: int | None = None
    response_time_ms: float
    app_latency_ms: float | None = None
    value_matches: bool | None = Field(
        default=None, description="GET only: whether the returned value equals the PUT value",
    )
    error_type: str | None = Field(
        default=None,
        description="http_error | connection_error | timeout | invalid_response | request_error",
    )
    error: str | None = None
    timestamp: str


class ProbeResult(BaseModel):
    """All observations from one probe run (PUT + GET)."""
    target_service: str
    key: str
    success: bool
    observations: list[ProbeObservation]


def make_probe_key(experiment_id: str) -> str:
    """Build a unique, experiment-specific key that won't collide with app data."""
    safe_id = "".join(c if c.isalnum() or c in "-_" else "-" for c in experiment_id)
    return f"{PROBE_KEY_PREFIX}-{safe_id}-{uuid.uuid4().hex[:12]}"


def _truncate(text: str) -> str:
    return text if len(text) <= _MAX_ERROR_LEN else text[:_MAX_ERROR_LEN] + "..."


def _error_detail(response: httpx.Response) -> str:
    """Extract a short error message from an error response without dumping the body."""
    try:
        body = response.json()
        if isinstance(body, dict) and "detail" in body:
            return _truncate(f"HTTP {response.status_code}: {body['detail']}")
    except ValueError:
        pass
    return f"HTTP {response.status_code}"


def _send(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    target_service: str,
    endpoint: str,
    key: str,
    params: dict[str, str] | None = None,
    expected_value: str | None = None,
) -> ProbeObservation:
    """Perform one request and convert every outcome into a ProbeObservation."""
    timestamp = datetime.now(timezone.utc).isoformat()
    base = dict(method=method, target_service=target_service, endpoint=endpoint,
                key=key, timestamp=timestamp)
    t0 = time.perf_counter()

    def elapsed() -> float:
        return round((time.perf_counter() - t0) * 1000, 2)

    try:
        response = client.request(method, url, params=params)
    except httpx.TimeoutException as exc:
        return ProbeObservation(**base, success=False, response_time_ms=elapsed(),
                                error_type="timeout",
                                error=_truncate(f"{type(exc).__name__}: {exc}"))
    except httpx.TransportError as exc:  # ConnectError, RemoteProtocolError, ...
        return ProbeObservation(**base, success=False, response_time_ms=elapsed(),
                                error_type="connection_error",
                                error=_truncate(f"{type(exc).__name__}: {exc}"))
    except httpx.HTTPError as exc:
        return ProbeObservation(**base, success=False, response_time_ms=elapsed(),
                                error_type="request_error",
                                error=_truncate(f"{type(exc).__name__}: {exc}"))

    response_time_ms = elapsed()
    status = response.status_code

    if not response.is_success:
        return ProbeObservation(**base, success=False, status_code=status,
                                response_time_ms=response_time_ms,
                                error_type="http_error", error=_error_detail(response))

    try:
        body = response.json()
    except ValueError:
        return ProbeObservation(**base, success=False, status_code=status,
                                response_time_ms=response_time_ms,
                                error_type="invalid_response",
                                error="response body is not valid JSON")
    if not isinstance(body, dict):
        return ProbeObservation(**base, success=False, status_code=status,
                                response_time_ms=response_time_ms,
                                error_type="invalid_response",
                                error=f"expected JSON object, got {type(body).__name__}")

    app_latency = body.get("latency_ms")
    app_latency_ms = float(app_latency) if isinstance(app_latency, (int, float)) else None

    value_matches: bool | None = None
    if expected_value is not None:
        value_matches = body.get("value") == expected_value

    return ProbeObservation(**base, success=True, status_code=status,
                            response_time_ms=response_time_ms,
                            app_latency_ms=app_latency_ms, value_matches=value_matches)


def probe_service(
    api_base_url: str,
    target_service: str,
    key: str,
    *,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Probe an API-backed service with a PUT followed by a GET on ``key``.

    Args:
        api_base_url: Base URL of the application under test, e.g. http://localhost:8081.
        target_service: ``"redis"`` or ``"postgres"``.
        key: Unique, experiment-specific key (see :func:`make_probe_key`).
        timeout: Per-request timeout in seconds.
        client: Optional pre-built httpx.Client (mainly for tests).

    Returns:
        A JSON-serializable dict matching :class:`ProbeResult`.

    Raises:
        ValueError: if ``target_service`` is not a supported probe target.
    """
    prefix = PROBE_ENDPOINTS.get(target_service)
    if prefix is None:
        raise ValueError(
            f"Unsupported probe target '{target_service}'. "
            f"Supported: {sorted(PROBE_ENDPOINTS)}"
        )

    endpoint = f"{prefix}/{quote(key, safe='')}"
    url = api_base_url.rstrip("/") + endpoint
    value = f"probe-{uuid.uuid4().hex[:8]}"
    common = dict(target_service=target_service, endpoint=endpoint, key=key)

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        put_obs = _send(http, "PUT", url, params={"value": value}, **common)
        get_obs = _send(http, "GET", url, expected_value=value, **common)
    finally:
        if owns_client:
            http.close()

    observations = [put_obs, get_obs]
    for obs in observations:
        if obs.success:
            logger.info(
                "probe %s %s %s → %s in %.1fms (app %.1fms)",
                target_service, obs.method, obs.endpoint, obs.status_code,
                obs.response_time_ms, obs.app_latency_ms or 0.0,
            )
        else:
            logger.warning(
                "probe %s %s %s FAILED [%s] status=%s in %.1fms: %s",
                target_service, obs.method, obs.endpoint, obs.error_type,
                obs.status_code, obs.response_time_ms, obs.error,
            )

    result = ProbeResult(
        target_service=target_service,
        key=key,
        success=all(o.success for o in observations),
        observations=observations,
    )
    return result.model_dump(mode="json")
