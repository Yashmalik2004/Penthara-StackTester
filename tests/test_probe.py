"""Unit tests for stacktester.probe (no network: uses httpx.MockTransport)."""
from __future__ import annotations

import json
from typing import Callable

import httpx
import pytest

from stacktester.probe import make_probe_key, probe_service

BASE = "http://api.test"


def _client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _fake_api(calls: list[httpx.Request]) -> Callable[[httpx.Request], httpx.Response]:
    """Minimal in-memory stand-in for api/app/main.py KV endpoints."""
    store: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path
        if request.method == "PUT":
            store[path] = request.url.params["value"]
            return httpx.Response(200, json={"key": path, "stored": "x", "latency_ms": 1.23})
        if path in store:
            return httpx.Response(200, json={"key": path, "value": store[path], "latency_ms": 0.45})
        return httpx.Response(404, json={"detail": "key not found"})

    return handler


@pytest.mark.parametrize("service,prefix", [("redis", "/kv/"), ("postgres", "/db/")])
def test_probe_uses_correct_endpoints_and_records_latency(service: str, prefix: str) -> None:
    calls: list[httpx.Request] = []
    key = make_probe_key("exp-1")
    result = probe_service(BASE, service, key, client=_client(_fake_api(calls)))

    assert [(r.method, r.url.path) for r in calls] == [
        ("PUT", f"{prefix}{key}"),
        ("GET", f"{prefix}{key}"),
    ]
    assert "value" in calls[0].url.params

    assert result["success"] is True
    assert result["target_service"] == service
    put_obs, get_obs = result["observations"]
    assert put_obs["method"] == "PUT" and get_obs["method"] == "GET"
    for obs in (put_obs, get_obs):
        assert obs["success"] is True
        assert obs["status_code"] == 200
        assert obs["target_service"] == service
        assert obs["response_time_ms"] >= 0
        assert obs["error"] is None and obs["error_type"] is None
    assert put_obs["app_latency_ms"] == 1.23
    assert get_obs["app_latency_ms"] == 0.45
    assert get_obs["value_matches"] is True
    json.dumps(result)  # JSON-serializable


def test_http_error_is_recorded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "redis circuit breaker OPEN — fast-failing"})

    result = probe_service(BASE, "redis", "k", client=_client(handler))
    assert result["success"] is False
    for obs in result["observations"]:
        assert obs["success"] is False
        assert obs["status_code"] == 503
        assert obs["error_type"] == "http_error"
        assert "circuit breaker OPEN" in obs["error"]
        assert obs["app_latency_ms"] is None
    json.dumps(result)


@pytest.mark.parametrize(
    "exc_factory,error_type",
    [
        (lambda req: httpx.ConnectError("connection refused", request=req), "connection_error"),
        (lambda req: httpx.ReadTimeout("timed out", request=req), "timeout"),
        (lambda req: httpx.ConnectTimeout("connect timed out", request=req), "timeout"),
    ],
)
def test_transport_errors_are_recorded(exc_factory, error_type: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc_factory(request)

    result = probe_service(BASE, "postgres", "k", client=_client(handler))
    assert result["success"] is False
    for obs in result["observations"]:
        assert obs["success"] is False
        assert obs["status_code"] is None
        assert obs["error_type"] == error_type
        assert obs["error"]
    json.dumps(result)


def test_non_json_response_is_recorded() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>oops</html>")

    result = probe_service(BASE, "redis", "k", client=_client(handler))
    assert result["success"] is False
    for obs in result["observations"]:
        assert obs["status_code"] == 200
        assert obs["error_type"] == "invalid_response"


def test_missing_latency_field_is_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    result = probe_service(BASE, "redis", "k", client=_client(handler))
    assert result["success"] is True
    assert all(o["app_latency_ms"] is None for o in result["observations"])


def test_unsupported_target_raises() -> None:
    with pytest.raises(ValueError):
        probe_service(BASE, "mysql", "k", client=_client(lambda r: httpx.Response(200)))


def test_probe_keys_are_unique_and_prefixed() -> None:
    keys = {make_probe_key("exp redis/latency") for _ in range(100)}
    assert len(keys) == 100
    for k in keys:
        assert k.startswith("chaosprobe-exp-redis-latency-")
        assert "/" not in k and " " not in k


# ── Deadline & payload ───────────────────────────────────────

def test_no_deadline_behaves_as_before() -> None:
    calls: list[httpx.Request] = []
    r = probe_service(BASE, "redis", make_probe_key("e"), client=_client(_fake_api(calls)))
    assert [c.method for c in calls] == ["PUT", "GET"]
    assert r["truncated"] is False and r["payload_bytes"] is None
    assert all(o["deadline_limited"] is False for o in r["observations"])


def test_expired_deadline_skips_requests() -> None:
    import time
    calls: list[httpx.Request] = []
    r = probe_service(BASE, "redis", make_probe_key("e"), client=_client(_fake_api(calls)),
                      deadline=time.monotonic() - 1)
    assert calls == [] and r["observations"] == []
    assert r["truncated"] is True and r["success"] is False


def test_get_skipped_when_deadline_passes_after_put(monkeypatch: pytest.MonkeyPatch) -> None:
    import stacktester.probe as probe_mod
    now = [100.0]
    monkeypatch.setattr(probe_mod.time, "monotonic", lambda: now[0])
    calls: list[httpx.Request] = []
    inner = _fake_api(calls)

    def slow(request: httpx.Request) -> httpx.Response:
        now[0] += 5.0  # the PUT consumes the remaining time
        return inner(request)

    r = probe_service(BASE, "redis", make_probe_key("e"), client=_client(slow), deadline=103.0)
    assert [c.method for c in calls] == ["PUT"]
    assert r["truncated"] is True and len(r["observations"]) == 1


def test_capped_timeout_is_flagged_deadline_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    import stacktester.probe as probe_mod
    monkeypatch.setattr(probe_mod.time, "monotonic", lambda: 100.0)
    seen: list[object] = []

    def hang(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions.get("timeout"))
        raise httpx.ReadTimeout("timed out", request=request)

    r = probe_service(BASE, "postgres", make_probe_key("e"), client=_client(hang),
                      deadline=102.5, timeout=10.0)
    assert all(o["error_type"] == "timeout" and o["deadline_limited"] for o in r["observations"])
    assert seen and seen[0]["read"] == pytest.approx(2.5)


def test_uncapped_timeout_is_not_deadline_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    import stacktester.probe as probe_mod
    monkeypatch.setattr(probe_mod.time, "monotonic", lambda: 100.0)

    def hang(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    r = probe_service(BASE, "postgres", make_probe_key("e"), client=_client(hang),
                      deadline=200.0, timeout=10.0)
    assert all(o["deadline_limited"] is False for o in r["observations"])


def test_payload_bytes_pads_value_and_round_trips() -> None:
    calls: list[httpx.Request] = []
    r = probe_service(BASE, "redis", make_probe_key("e"), client=_client(_fake_api(calls)),
                      payload_bytes=4096)
    assert len(calls[0].url.params["value"]) == 4096
    assert r["payload_bytes"] == 4096
    assert r["observations"][1]["value_matches"] is True
