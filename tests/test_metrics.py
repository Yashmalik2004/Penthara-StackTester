"""Unit tests for stacktester.metrics (deterministic, no network)."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from stacktester import executor
from stacktester.metrics import (
    RecoveryStatus,
    calculate_experiment_metrics,
    calculate_recovery_time,
    calculate_stage_metrics,
    percentile_nearest_rank,
)

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _iso(offset_s: float) -> str:
    return (T0 + timedelta(seconds=offset_s)).isoformat()


def req(method: str, ms: Any, ok: bool = True, at: float = 0.0, app: Any = None) -> dict:
    return {"method": method, "success": ok, "response_time_ms": ms,
            "app_latency_ms": app, "timestamp": _iso(at)}


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and math.isfinite(v)


def cycle(put_ms: Any, get_ms: Any, ok: bool = True, at: float = 0.0,
          put_ok: bool | None = None, get_ok: bool | None = None) -> dict:
    put_ok = ok if put_ok is None else put_ok
    get_ok = ok if get_ok is None else get_ok
    return {"success": put_ok and get_ok, "observations": [
        req("PUT", put_ms, put_ok, at),
        req("GET", get_ms, get_ok, at + (put_ms / 1000 if _finite(put_ms) else 0)),
    ]}


# ── Stage metrics ────────────────────────────────────────────

def test_average_max_and_counts() -> None:
    m = calculate_stage_metrics([cycle(10, 20), cycle(30, 40)])
    assert m.average_latency_ms == 25.0
    assert m.max_latency_ms == 40.0
    assert (m.total_requests, m.successful_requests, m.failed_requests) == (4, 4, 0)
    assert m.latency_samples == 4
    assert m.success_rate == 100.0 and m.error_rate == 0.0


def test_p95_nearest_rank() -> None:
    values = list(range(1, 21))  # 1..20 → rank ceil(0.95*20)=19 → 19
    assert percentile_nearest_rank(values, 95) == 19
    assert percentile_nearest_rank([5, 1, 3], 95) == 5  # small n → max
    assert percentile_nearest_rank([], 95) is None

    cycles = [cycle(v, v + 1) for v in range(0, 40, 2)]  # 40 samples: 0..39
    assert calculate_stage_metrics(cycles).p95_latency_ms == 37.0  # rank 38


def test_success_and_error_rates_count_each_request() -> None:
    cycles = [cycle(10, 10), cycle(3000, 3000, ok=False), cycle(10, 10, put_ok=True, get_ok=False)]
    m = calculate_stage_metrics(cycles)
    assert (m.total_requests, m.successful_requests, m.failed_requests) == (6, 3, 3)
    assert m.success_rate == 50.0 and m.error_rate == 50.0
    # failed requests still contribute their client-observed time
    assert m.max_latency_ms == 3000.0


def test_rates_sum_to_100_with_rounding() -> None:
    m = calculate_stage_metrics([cycle(1, 1), {"observations": [req("PUT", 1, False)]}])
    assert m.success_rate == pytest.approx(66.67) and m.error_rate == pytest.approx(33.33)
    assert m.success_rate + m.error_rate == pytest.approx(100.0)


def test_empty_stage_yields_none_not_zero() -> None:
    m = calculate_stage_metrics([])
    assert m.average_latency_ms is None and m.p95_latency_ms is None and m.max_latency_ms is None
    assert m.success_rate is None and m.error_rate is None
    assert m.total_requests == 0


def test_missing_and_invalid_response_times_skipped_for_latency_only() -> None:
    cycles = [{"observations": [
        req("PUT", 10), req("GET", None), req("PUT", -5), req("GET", math.nan),
        req("PUT", math.inf), req("GET", "12"), req("PUT", True), req("GET", 30),
    ]}]
    m = calculate_stage_metrics(cycles)
    assert m.total_requests == 8            # still counted for rates
    assert m.latency_samples == 2
    assert m.average_latency_ms == 20.0


def test_all_requests_failed_without_timing() -> None:
    m = calculate_stage_metrics([cycle(None, None, ok=False)])
    assert m.error_rate == 100.0 and m.success_rate == 0.0
    assert m.average_latency_ms is None


def test_connection_and_timeout_errors_from_real_probe_shape() -> None:
    """Failure observations as emitted by probe_service()."""
    conn = {"method": "PUT", "success": False, "status_code": None, "response_time_ms": 2.5,
            "error_type": "connection_error", "app_latency_ms": None, "timestamp": _iso(0)}
    tout = dict(conn, method="GET", response_time_ms=10000.0, error_type="timeout")
    m = calculate_stage_metrics([{"success": False, "observations": [conn, tout]}])
    assert m.failed_requests == 2 and m.error_rate == 100.0
    assert m.max_latency_ms == 10000.0


def test_app_latency_kept_separate() -> None:
    c = {"observations": [req("PUT", 100, app=5), req("GET", 50, app=None)]}
    m = calculate_stage_metrics([c])
    assert m.average_latency_ms == 75.0
    assert m.average_app_latency_ms == 5.0


def test_malformed_entries_counted_not_guessed() -> None:
    cycles = [
        "garbage",
        None,
        {"no_observations": True},
        {"success": False, "observations": [], "error": "RuntimeError: boom"},  # probe crashed
        {"observations": ["x", {"method": "PUT"}, req("GET", 10)]},           # 2 bad requests
    ]
    m = calculate_stage_metrics(cycles)
    assert m.malformed_entries == 6
    assert m.total_requests == 1 and m.average_latency_ms == 10.0
    assert calculate_stage_metrics("not a list").malformed_entries == 1


# ── Comparison metrics ───────────────────────────────────────

def _obs(baseline, during, recovery) -> dict:
    return {"baseline": baseline, "during_fault": during, "recovery": recovery}


def test_latency_increase_and_reduction() -> None:
    m = calculate_experiment_metrics(
        _obs([cycle(10, 10)], [cycle(300, 500)], [cycle(20, 20, at=1)]),
        inject_ok=True, cleanup_completed_at=_iso(0),
    )
    assert m.baseline.average_latency_ms == 10.0
    assert m.during_fault.average_latency_ms == 400.0
    assert m.latency_increase_percent == 3900.0                     # (400-10)/10
    assert m.latency_reduction_percent == 95.0                      # (400-20)/400


def test_zero_baseline_latency_gives_none() -> None:
    m = calculate_experiment_metrics(
        _obs([cycle(0, 0)], [cycle(100, 100)], [cycle(0, 0, at=1)]),
        inject_ok=True, cleanup_completed_at=_iso(0),
    )
    assert m.baseline.average_latency_ms == 0.0
    assert m.latency_increase_percent is None
    assert m.recovery_time_seconds is None
    assert m.recovery_status == RecoveryStatus.UNDETERMINED


def test_missing_stages_give_none_comparisons() -> None:
    m = calculate_experiment_metrics(_obs([], [], []), inject_ok=True, cleanup_completed_at=_iso(0))
    assert m.latency_increase_percent is None and m.latency_reduction_percent is None
    assert m.recovery_status == RecoveryStatus.UNDETERMINED
    m2 = calculate_experiment_metrics(None, inject_ok=True, cleanup_completed_at=None)
    assert m2.baseline.total_requests == 0


# ── Recovery time ────────────────────────────────────────────

def test_recovery_time_first_qualifying_cycle() -> None:
    # baseline avg 10ms → threshold 15ms; cleanup at t=0
    rec = [
        cycle(200, 200, at=0.1),                  # too slow
        cycle(10, 10, at=1.0, put_ok=True, get_ok=False),  # GET failed
        cycle(12, 14, at=2.0),                    # ✓ completes at 2.0 + 0.012 + 0.014
        cycle(5, 5, at=3.0),
    ]
    t, status = calculate_recovery_time(rec, 10.0, _iso(0))
    assert status == RecoveryStatus.RECOVERED
    assert t == pytest.approx(2.026)


def test_recovery_threshold_is_inclusive() -> None:
    t, status = calculate_recovery_time([cycle(15, 15, at=1)], 10.0, _iso(0))
    assert status == RecoveryStatus.RECOVERED and t == pytest.approx(1.03)


def test_recovery_never_satisfied_is_null() -> None:
    rec = [cycle(100, 100, at=1), cycle(10, 10, ok=False, at=2)]
    assert calculate_recovery_time(rec, 10.0, _iso(0)) == (None, RecoveryStatus.NOT_RECOVERED)


def test_recovery_needs_both_put_and_get() -> None:
    rec = [{"observations": [req("GET", 5, at=1)]}]
    assert calculate_recovery_time(rec, 10.0, _iso(0)) == (None, RecoveryStatus.NOT_RECOVERED)


def test_recovery_with_incomplete_or_malformed_cycles() -> None:
    rec = [
        {"success": False, "observations": [], "error": "boom"},
        {"observations": [req("PUT", 5, at=1), {"method": "GET"}]},   # malformed GET
        {"observations": [req("PUT", 5, at=1), dict(req("GET", 5), timestamp="bad")]},
    ]
    assert calculate_recovery_time(rec, 10.0, _iso(0)) == (None, RecoveryStatus.NOT_RECOVERED)


def test_recovery_ignores_cycles_before_cleanup() -> None:
    rec = [cycle(5, 5, at=-3), cycle(5, 5, at=1)]
    t, status = calculate_recovery_time(rec, 10.0, _iso(0))
    assert status == RecoveryStatus.RECOVERED and t == pytest.approx(1.01)


def test_recovery_failed_injection_not_applicable() -> None:
    m = calculate_experiment_metrics(
        _obs([cycle(10, 10)], [], []), inject_ok=False, cleanup_completed_at=_iso(0),
    )
    assert m.recovery_time_seconds is None
    assert m.recovery_status == RecoveryStatus.NOT_APPLICABLE
    assert m.baseline.total_requests == 2


def test_recovery_cleanup_failure_is_undetermined() -> None:
    m = calculate_experiment_metrics(
        _obs([cycle(10, 10)], [cycle(500, 500)], [cycle(5, 5, at=1)]),
        inject_ok=True, cleanup_completed_at=None,
    )
    assert m.recovery_time_seconds is None
    assert m.recovery_status == RecoveryStatus.UNDETERMINED
    assert m.recovery.success_rate == 100.0  # stage metrics still computed


def test_recovery_no_recovery_observations_is_undetermined() -> None:
    assert calculate_recovery_time([], 10.0, _iso(0)) == (None, RecoveryStatus.UNDETERMINED)
    assert calculate_recovery_time([cycle(5, 5, at=1)], None, _iso(0)) == (
        None, RecoveryStatus.UNDETERMINED)
    assert calculate_recovery_time([cycle(5, 5, at=1)], 10.0, "not-a-time") == (
        None, RecoveryStatus.UNDETERMINED)


# ── Serialization & executor integration ─────────────────────

def test_metrics_json_serializable() -> None:
    m = calculate_experiment_metrics(
        _obs([cycle(10, 10)], [cycle(math.nan, 300, ok=False)], [cycle(10, 10, at=1)]),
        inject_ok=True, cleanup_completed_at=_iso(0),
    )
    dumped = json.loads(json.dumps(m.model_dump(mode="json")))
    assert dumped["recovery_status"] == "recovered"
    assert set(dumped) >= {"baseline", "during_fault", "recovery", "latency_increase_percent",
                           "latency_reduction_percent", "recovery_time_seconds"}


_EXP = {
    "experiment_id": "exp-redis-latency-01", "target_service": "redis", "fault_type": "latency",
    "duration_seconds": 0, "rationale": "r", "expected_impact": "e", "risk_level": "low",
    "rollback": "undo", "latency_ms": 100,
}


def _run_node(monkeypatch: pytest.MonkeyPatch, handler, inject_error: Exception | None = None) -> dict:
    """Run node_execute_experiment with real probe_service over a mock transport."""
    def inject(*a: Any) -> None:
        if inject_error:
            raise inject_error

    real_probe = executor.probe_service
    monkeypatch.setattr(executor, "_inject_toxic", inject)
    monkeypatch.setattr(executor, "_remove_toxic", lambda *a: None)
    monkeypatch.setattr(executor, "_check_health",
                        lambda url: (executor.ServiceStatus.HEALTHY, {"status": "healthy"}))
    monkeypatch.setattr(executor, "probe_service", lambda url, svc, key, **kw: real_probe(
        url, svc, key, client=httpx.Client(transport=httpx.MockTransport(handler))))
    return executor.node_execute_experiment({
        "experiments": [_EXP], "current_index": 0, "results": [], "api_base_url": "http://api.test",
        # real clock: zero-length window → exactly the minimum 3 back-to-back recovery cycles
        "recovery_window_seconds": 0, "recovery_probe_interval_seconds": 0,
    })["results"][0]


def _ok_handler(request: httpx.Request) -> httpx.Response:
    if request.method == "PUT":
        return httpx.Response(200, json={"latency_ms": 1.0})
    return httpx.Response(200, json={"value": "?", "latency_ms": 1.0})


def test_metrics_attached_to_experiment_result(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_node(monkeypatch, _ok_handler)
    m = result["metrics"]
    assert m["baseline"]["total_requests"] == 6        # 3 cycles × (PUT + GET)
    assert m["recovery"]["total_requests"] == 6
    assert m["during_fault"]["total_requests"] == 0    # duration 0
    assert m["baseline"]["success_rate"] == 100.0
    assert m["baseline"]["average_app_latency_ms"] == 1.0
    assert result["cleanup_completed_at"] is not None
    assert m["recovery_status"] in ("recovered", "recovery_timeout")
    assert m["recovery_window_seconds"] == 0 and m["recovery_cycles_observed"] == 3
    if m["recovery_status"] == "recovered":
        assert m["recovery_time_seconds"] >= 0
    json.dumps(result)
    executor.ExperimentResult(**json.loads(json.dumps(result, default=str)))


def test_metrics_for_failed_injection(monkeypatch: pytest.MonkeyPatch) -> None:
    err = httpx.ConnectError("toxiproxy down", request=httpx.Request("POST", "http://t"))
    result = _run_node(monkeypatch, _ok_handler, inject_error=err)
    m = result["metrics"]
    assert result["inject_ok"] is False
    assert m["baseline"]["total_requests"] == 6
    assert m["during_fault"]["total_requests"] == 0 and m["recovery"]["total_requests"] == 0
    assert m["recovery_time_seconds"] is None
    assert m["recovery_status"] == "not_applicable"


def test_metrics_when_all_probes_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    m = _run_node(monkeypatch, refuse)["metrics"]
    assert m["baseline"]["error_rate"] == 100.0
    assert m["recovery_status"] == "not_recovered"
    assert m["recovery_time_seconds"] is None


# ── Recovery window classification & truncated requests ─────

def test_window_slow_but_successful_is_recovery_timeout() -> None:
    cycles = [cycle(900, 900, at=1), cycle(800, 800, at=3)]  # all succeed, latency > 1.5×100
    t, status = calculate_recovery_time(cycles, 100.0, _iso(0), recovery_window_seconds=30)
    assert (t, status) == (None, RecoveryStatus.RECOVERY_TIMEOUT)


def test_window_still_failing_is_not_recovered() -> None:
    cycles = [cycle(900, 900, at=1), cycle(5, 5, ok=False, at=3)]
    t, status = calculate_recovery_time(cycles, 100.0, _iso(0), recovery_window_seconds=30)
    assert (t, status) == (None, RecoveryStatus.NOT_RECOVERED)


def test_window_with_healthy_cycle_is_recovered() -> None:
    cycles = [cycle(5, 5, ok=False, at=1), cycle(50, 50, at=16)]
    t, status = calculate_recovery_time(cycles, 100.0, _iso(0), recovery_window_seconds=30)
    assert status == RecoveryStatus.RECOVERED and t == pytest.approx(16.1)


def test_without_window_slow_success_keeps_legacy_not_recovered() -> None:
    cycles = [cycle(900, 900, at=1)]
    assert calculate_recovery_time(cycles, 100.0, _iso(0))[1] == RecoveryStatus.NOT_RECOVERED


def test_is_healthy_recovery_cycle_matches_calculation() -> None:
    from stacktester.metrics import is_healthy_recovery_cycle
    assert is_healthy_recovery_cycle(cycle(50, 50), 100.0)
    assert not is_healthy_recovery_cycle(cycle(200, 200), 100.0)
    assert not is_healthy_recovery_cycle(cycle(5, 5, get_ok=False), 100.0)
    assert not is_healthy_recovery_cycle(cycle(5, 5), None)


def test_deadline_limited_requests_are_excluded_and_counted() -> None:
    c = cycle(10, 20)
    cut = {"success": False, "observations": [
        req("PUT", 3000, ok=False), {**req("GET", 1500, ok=False), "deadline_limited": True}]}
    m = calculate_stage_metrics([c, cut])
    assert m.truncated_requests == 1
    assert m.total_requests == 3 and m.failed_requests == 1
    assert m.latency_samples == 3 and m.max_latency_ms == 3000.0


def test_window_fields_only_when_windowed() -> None:
    obs = {"baseline": [cycle(10, 10)], "during_fault": [], "recovery": [cycle(10, 10, at=1)]}
    legacy = calculate_experiment_metrics(obs, inject_ok=True, cleanup_completed_at=_iso(0))
    assert legacy.recovery_window_seconds is None and legacy.recovery_cycles_observed is None
    assert legacy.recovery_observation_ended is None
    windowed = calculate_experiment_metrics(
        obs, inject_ok=True, cleanup_completed_at=_iso(0),
        recovery_window_seconds=30, recovery_observation_ended="healthy")
    assert windowed.recovery_window_seconds == 30
    assert windowed.recovery_cycles_observed == 1
    assert windowed.recovery_observation_ended == "healthy"
    assert windowed.recovery_status == RecoveryStatus.RECOVERED


def test_fully_skipped_truncated_cycle_is_not_malformed() -> None:
    m = calculate_stage_metrics([cycle(10, 10), {"success": False, "observations": [],
                                                 "truncated": True}])
    assert m.malformed_entries == 0 and m.total_requests == 2
