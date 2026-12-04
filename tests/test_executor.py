"""Tests for the three-stage (baseline → during fault → recovery) executor workflow.

No network or Docker: toxiproxy calls, health checks and probes are stubbed, and
``executor.time`` is replaced with a fake clock so timing is deterministic.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from stacktester import executor
from stacktester.executor import ServiceStatus

API = "http://api.test"


class FakeTime:
    """Deterministic stand-in for the ``time`` module used by the executor."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds >= 0, f"negative sleep {seconds}"
        self.sleeps.append(seconds)
        self.now += seconds


class Harness:
    """Stubs every external call and records an ordered event log.

    Models live Toxiproxy state (toxics + enabled flag) so cleanup verification,
    escalation and the final sweep can be exercised without a network.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, probe_cost: float = 0.5) -> None:
        self.clock = FakeTime()
        self.events: list[tuple[str, float]] = []
        self.probe_keys: list[str] = []
        self.probe_kwargs: list[dict[str, Any]] = []
        self.probe_cost = probe_cost
        self.probe_error: Exception | None = None
        self.inject_error: Exception | None = None
        self.cleanup_error: Exception | None = None
        self.toxiproxy_down = False
        self.toxics: list[str] = []
        self.unrelated_toxics: list[str] = []
        self.enabled = True
        self.readiness: list[tuple[ServiceStatus, dict[str, Any]]] = []
        self.unhealthy_until: float | None = None   # recovery probes fail before this time
        self.slow_until: float | None = None        # recovery probes succeed but slowly
        self.fail_removes = 0                       # next N toxic removals fail with HTTP 500
        self.on_health: Any = None                  # optional hook run at the fault-time check

        monkeypatch.setattr(executor, "time", self.clock)
        monkeypatch.setattr(executor, "probe_service", self._probe)
        monkeypatch.setattr(executor, "_inject_toxic", self._inject_toxic)
        monkeypatch.setattr(executor, "_disable_proxy", self._disable_proxy)
        monkeypatch.setattr(executor, "_remove_toxic", self._remove_toxic)
        monkeypatch.setattr(executor, "_enable_proxy", self._enable_proxy)
        monkeypatch.setattr(executor, "_check_health", self._health)
        monkeypatch.setattr(executor, "_readiness_check", self._ready)
        monkeypatch.setattr(executor, "_get_proxy", self._get_proxy)
        monkeypatch.setattr(executor, "_list_proxies", self._list_proxies)
        monkeypatch.setattr(executor, "_reset_toxiproxy", self._reset)

    @property
    def fault_active(self) -> bool:
        return bool(self.toxics) or not self.enabled

    def _log(self, name: str) -> None:
        self.events.append((name, self.clock.now))

    def _probe(self, url: str, service: str, key: str, **kw: Any) -> dict[str, Any]:
        self._log("probe:fault" if self.fault_active else "probe:clean")
        self.probe_keys.append(key)
        self.probe_kwargs.append(kw)
        cost = self.probe_cost
        if kw.get("deadline") is not None:               # probe_service caps at the deadline
            cost = max(0.0, min(cost, kw["deadline"] - self.clock.now))
        self.clock.now += cost
        if self.probe_error:
            raise self.probe_error
        ok = not self.fault_active and not (
            self.unhealthy_until is not None and self.clock.now < self.unhealthy_until)
        slow = self.slow_until is not None and self.clock.now < self.slow_until
        ms = 1000.0 if slow else 10.0
        ts = datetime.now(timezone.utc).isoformat()
        return {"target_service": service, "key": key, "success": ok,
                "observations": [{"method": m, "success": ok, "response_time_ms": ms,
                                  "timestamp": ts} for m in ("PUT", "GET")]}

    def _down(self) -> None:
        if self.toxiproxy_down:
            raise httpx.ConnectError("toxiproxy down", request=httpx.Request("GET", "http://toxi"))

    def _inject_toxic(self, base: str, proxy: str, payload: dict[str, Any]) -> None:
        self._log("inject_toxic")
        if self.inject_error:
            raise self.inject_error
        self.toxics.append(payload["name"])

    def _disable_proxy(self, base: str, proxy: str) -> None:
        self._log("disable_proxy")
        if self.inject_error:
            raise self.inject_error
        self.enabled = False

    def _remove_toxic(self, base: str, proxy: str, name: str) -> None:
        self._log("remove_toxic")
        if self.cleanup_error:
            raise self.cleanup_error
        if self.fail_removes > 0:
            self.fail_removes -= 1
            req = httpx.Request("DELETE", "http://toxi")
            raise httpx.HTTPStatusError("500", request=req, response=httpx.Response(500, request=req))
        if name not in self.toxics:
            req = httpx.Request("DELETE", "http://toxi")
            raise httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))
        self.toxics.remove(name)

    def _enable_proxy(self, base: str, proxy: str) -> None:
        self._log("enable_proxy")
        if self.cleanup_error:
            raise self.cleanup_error
        self.enabled = True

    def _proxy_state(self, proxy: str) -> dict[str, Any]:
        return {"name": proxy, "enabled": self.enabled,
                "toxics": [{"name": n} for n in self.toxics + self.unrelated_toxics]}

    def _get_proxy(self, base: str, proxy: str) -> dict[str, Any]:
        self._down()
        return self._proxy_state(proxy)

    def _list_proxies(self, base: str) -> dict[str, Any]:
        self._down()
        return {"redis": self._proxy_state("redis")}

    def _reset(self, base: str) -> None:
        self._log("reset")
        self._down()
        self.toxics, self.unrelated_toxics, self.enabled = [], [], True

    def _health(self, url: str) -> tuple[ServiceStatus, dict[str, Any]]:
        self._log("health")
        if self.on_health:
            self.on_health()
        return ServiceStatus.DEGRADED, {"status": "degraded"}

    def _ready(self, url: str) -> tuple[ServiceStatus, dict[str, Any]]:
        self._log("preflight")
        if self.readiness:
            return self.readiness.pop(0)
        return ServiceStatus.HEALTHY, {"status": "healthy", "checks": {"redis": "ok"}}

    def names(self) -> list[str]:
        return [e[0] for e in self.events]


def _experiment(fault_type: str = "latency", duration: int = 10, target: str = "redis") -> dict:
    return {
        "experiment_id": f"exp-{target}-{fault_type}-01",
        "target_service": target,
        "fault_type": fault_type,
        "duration_seconds": duration,
        "rationale": "r",
        "expected_impact": "e",
        "risk_level": "low",
        "rollback": "undo",
        "latency_ms": 100,
    }


def _run(exp: dict) -> dict[str, Any]:
    out = executor.node_execute_experiment({
        "experiments": [exp], "current_index": 0, "results": [], "api_base_url": API,
    })
    return out["results"][-1]


@pytest.fixture
def h(monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(monkeypatch)


# ── Ordering & stage contents ────────────────────────────────

def test_full_stage_ordering_for_toxic_fault(h: Harness) -> None:
    result = _run(_experiment("latency", duration=10))
    names = h.names()

    inject_i = names.index("inject_toxic")
    cleanup_i = names.index("remove_toxic")
    assert names[:inject_i] == ["preflight"] + ["probe:clean"] * 3      # preflight, then baseline
    during = names[inject_i + 1:names.index("health")]
    assert during and all(n == "probe:fault" for n in during)           # probes while fault active
    assert names.index("health") < cleanup_i                            # healthcheck while fault active
    assert names[cleanup_i + 1:] == ["probe:clean"] * 3                 # recovery after cleanup

    obs = result["observations"]
    assert len(obs["baseline"]) == 3
    assert len(obs["during_fault"]) == len(during)
    assert len(obs["recovery"]) == 3
    assert all(o["success"] for o in obs["baseline"] + obs["recovery"])
    assert not any(o["success"] for o in obs["during_fault"])
    assert result["inject_ok"] is True and result["cleanup_ok"] is True
    assert result["error"] is None
    assert h.fault_active is False                                      # no fault left behind


def test_partition_disables_then_reenables_proxy(h: Harness) -> None:
    result = _run(_experiment("partition", duration=4))
    names = h.names()
    assert names.index("disable_proxy") < names.index("enable_proxy")
    assert "inject_toxic" not in names and "remove_toxic" not in names
    assert names[names.index("enable_proxy") + 1:] == ["probe:clean"] * 3
    assert result["cleanup_ok"] is True
    assert h.fault_active is False


# ── Sampling interval & duration ─────────────────────────────

def test_during_fault_sampling_interval_and_duration(h: Harness) -> None:
    _run(_experiment(duration=10))
    inject_t = dict(h.events)["inject_toxic"]
    fault_probe_times = [t - inject_t for n, t in h.events if n == "probe:fault"]
    # every 2s from injection, 0.5s probe time subtracted from the sleep
    assert fault_probe_times == [0.0, 2.0, 4.0, 6.0, 8.0]
    assert dict(h.events)["health"] - inject_t == pytest.approx(10.0)   # loop covers the duration
    assert 10 not in h.clock.sleeps                                     # no extra full-duration sleep


def test_slow_probes_do_not_overlap_or_start_after_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch, probe_cost=3.0)  # probe slower than the 2s interval
    _run(_experiment(duration=10))
    inject_t = dict(h.events)["inject_toxic"]
    starts = [t - inject_t for n, t in h.events if n == "probe:fault"]
    assert starts == [0.0, 3.0, 6.0, 9.0]       # back-to-back, never concurrent
    assert all(s < 10 for s in starts)          # none started after the deadline


def test_zero_duration_has_no_during_fault_probes(h: Harness) -> None:
    result = _run(_experiment(duration=0))
    assert result["observations"]["during_fault"] == []
    assert len(result["observations"]["recovery"]) == 3


# ── Probe key reuse ──────────────────────────────────────────

def test_same_probe_key_used_for_every_cycle(h: Harness) -> None:
    result = _run(_experiment(duration=6))
    assert len(h.probe_keys) == 3 + 3 + 3
    assert set(h.probe_keys) == {result["probe_key"]}
    assert result["probe_key"].startswith("chaosprobe-exp-redis-latency-01-")


def test_probe_key_is_unique_per_experiment(h: Harness) -> None:
    k1 = _run(_experiment(duration=0))["probe_key"]
    k2 = _run(_experiment(duration=0))["probe_key"]
    assert k1 != k2


# ── Failure handling & cleanup guarantees ────────────────────

def test_failed_probes_are_recorded_and_cleanup_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uses the real probe_service with a refusing transport."""
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    real_probe = executor.probe_service
    h = Harness(monkeypatch)
    monkeypatch.setattr(
        executor, "probe_service",
        # The deadline comes from the fake clock, so it is not forwarded to the real probe.
        lambda url, svc, key, **kw: (h._log("probe"), real_probe(
            url, svc, key, client=httpx.Client(transport=httpx.MockTransport(refuse))))[1],
    )
    result = _run(_experiment(duration=4))
    assert "remove_toxic" in h.names()
    assert result["cleanup_ok"] is True
    for stage in ("baseline", "during_fault", "recovery"):
        assert result["observations"][stage]
        for cycle in result["observations"][stage]:
            assert cycle["success"] is False
            assert [o["error_type"] for o in cycle["observations"]] == ["connection_error"] * 2
    json.dumps(result)


def test_unexpected_probe_exception_does_not_block_cleanup(h: Harness) -> None:
    h.probe_error = RuntimeError("boom")
    result = _run(_experiment(duration=4))
    assert "remove_toxic" in h.names()
    assert result["cleanup_ok"] is True
    assert h.fault_active is False
    for stage in ("baseline", "during_fault", "recovery"):
        assert result["observations"][stage]
        assert all(c["success"] is False and "boom" in c["error"]
                   for c in result["observations"][stage])


def test_observation_loop_crash_still_cleans_up(
    h: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def crash(*a: Any, **k: Any) -> list:
        raise RuntimeError("loop exploded")

    monkeypatch.setattr(executor, "_observe_during_fault", crash)
    result = _run(_experiment(duration=4))
    assert h.names().index("remove_toxic") > h.names().index("inject_toxic")
    assert result["cleanup_ok"] is True
    assert "during-fault observation failed: loop exploded" in result["error"]
    assert len(result["observations"]["recovery"]) == 3


def test_cleanup_runs_even_if_exception_escapes(
    h: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def crash(url: str) -> Any:
        raise KeyboardInterrupt  # not caught by the node; must still trigger finally

    monkeypatch.setattr(executor, "_check_health", crash)
    with pytest.raises(KeyboardInterrupt):
        _run(_experiment(duration=2))
    assert "remove_toxic" in h.names()
    assert h.fault_active is False


def test_failed_injection_skips_fault_stages(h: Harness) -> None:
    req = httpx.Request("DELETE", "http://toxi/proxies/redis/toxics/x")
    h.inject_error = httpx.ConnectError("toxiproxy down", request=req)
    h.cleanup_error = httpx.HTTPStatusError(
        "not found", request=req, response=httpx.Response(404, request=req),
    )
    result = _run(_experiment(duration=10))

    assert result["inject_ok"] is False
    assert len(result["observations"]["baseline"]) == 3
    assert result["observations"]["during_fault"] == []
    assert result["observations"]["recovery"] == []
    assert "remove_toxic" in h.names()                 # cleanup still attempted
    assert result["cleanup_ok"] is True                # 404 = nothing to remove
    assert "inject failed" in result["error"]
    assert h.clock.sleeps == []                        # no pointless fault-duration wait


def test_cleanup_failure_is_reported(h: Harness) -> None:
    def outage() -> None:  # toxiproxy disappears after the fault was injected
        h.toxiproxy_down = True
        h.cleanup_error = httpx.ConnectError("toxiproxy down", request=httpx.Request("DELETE", "http://x"))
    h.on_health = outage
    result = _run(_experiment(duration=2))
    assert result["inject_ok"] is True
    assert result["cleanup_ok"] is False
    assert result["cleanup_method"] == "failed" and result["cleanup_verified"] is False
    assert "cleanup failed" in result["error"]
    assert any("toxiproxy down" in e for e in result["cleanup_errors"])
    assert result["cleanup_completed_at"] is None


def test_unprobeable_target_still_waits_and_cleans_up(h: Harness) -> None:
    exp = _experiment(duration=5, target="kafka")
    result = executor.node_execute_experiment({
        "experiments": [exp], "current_index": 0, "results": [],
        "api_base_url": API, "proxy_api_map": {"kafka": "http://toxi"},
    })["results"][0]
    assert result["probe_key"] is None
    assert result["observations"] == {"baseline": [], "during_fault": [], "recovery": []}
    assert h.clock.sleeps == [5]
    assert h.names() == ["preflight", "inject_toxic", "health", "remove_toxic"]


# ── Classification, serialization, graph ─────────────────────

def test_status_still_comes_from_healthcheck(h: Harness) -> None:
    result = _run(_experiment(duration=2))
    assert result["status"] == "degraded"
    assert result["health_response"] == {"status": "degraded"}


@pytest.mark.parametrize("statuses,expected_prefix", [
    (["healthy", "healthy"], "RESILIENT"),
    (["healthy", "degraded"], "PARTIALLY RESILIENT"),
    (["degraded", "failed"], "VULNERABLE"),
])
def test_summarize_classification_unchanged(statuses: list[str], expected_prefix: str) -> None:
    results = [
        executor.ExperimentResult(experiment_id=f"e{i}", target_service="redis",
                                  fault_type="latency", status=s).model_dump()
        for i, s in enumerate(statuses)
    ]
    plan = {"summary": "s", "total_experiments": 0, "experiments": [], "execution_order": []}
    report = executor.node_summarize({"plan": plan, "results": results})["report"]
    assert report["overall_status"].startswith(expected_prefix + " ")


def test_result_is_json_serializable(h: Harness) -> None:
    result = _run(_experiment(duration=4))
    round_tripped = json.loads(json.dumps(result))
    assert set(round_tripped["observations"]) == {"baseline", "during_fault", "recovery"}
    executor.ExperimentResult(**round_tripped)  # model round-trip still valid


def test_graph_compiles_and_executes_end_to_end(
    h: Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        executor, "analyze_experiment",
        lambda **kw: {"experiment_id": kw["experiment"].experiment_id,
                      "rca_markdown": "stub", "report_path": ""},
    )
    exps = [_experiment("latency", duration=4), _experiment("partition", duration=2, target="postgres")]
    plan = {"summary": "test plan", "total_experiments": 2, "experiments": exps,
            "execution_order": [e["experiment_id"] for e in exps]}

    graph = executor.build_executor_graph()
    out = graph.invoke({"plan": plan, "api_base_url": API,
                        "proxy_api_map": {"redis": "http://t1", "postgres": "http://t2"}})

    report = out["report"]
    assert report["total_experiments"] == 2
    assert report["overall_status"].startswith("PARTIALLY RESILIENT")
    assert [a["rca_markdown"] for a in out["analyses"]] == ["stub", "stub"]
    for r in report["results"]:
        assert len(r["observations"]["baseline"]) == 3
        assert r["observations"]["during_fault"]
        assert len(r["observations"]["recovery"]) == 3
    assert h.fault_active is False
    json.dumps(report)


# ── Recovery observation window ──────────────────────────────

def _recovery_times(h: Harness) -> list[float]:
    clean_t = [t for n, t in h.events if n in ("remove_toxic", "enable_proxy")][-1]
    return [t - clean_t for n, t in h.events if n == "probe:clean" and t >= clean_t]


def test_recovery_stops_after_confirmed_healthy_cycles(h: Harness) -> None:
    result = _run(_experiment(duration=2))
    m = result["metrics"]
    assert len(result["observations"]["recovery"]) == 3          # min cycles, all healthy
    assert m["recovery_observation_ended"] == "healthy"
    assert m["recovery_window_seconds"] == 30.0 and m["recovery_cycles_observed"] == 3
    assert m["recovery_status"] == "recovered"


def test_recovery_waits_for_circuit_breaker(h: Harness) -> None:
    h.on_health = lambda: setattr(h, "unhealthy_until", h.clock.now + 15.0)
    result = _run(_experiment("partition", duration=2))
    times = _recovery_times(h)
    assert times[:3] == [0.0, 2.0, 4.0]                           # probed every 2s, not back-to-back
    assert result["metrics"]["recovery_observation_ended"] == "healthy"
    assert result["metrics"]["recovery_status"] == "recovered"    # old 3-cycle probe: not_recovered
    assert times[-1] - times[-2] == 2.0 and times[-2] >= 14.5     # 2 healthy cycles after the CB window
    assert max(times) < 30


def test_recovery_window_elapsed_slow_is_recovery_timeout(h: Harness) -> None:
    h.on_health = lambda: setattr(h, "slow_until", h.clock.now + 1000)
    result = _run(_experiment(duration=2))
    m = result["metrics"]
    assert m["recovery_observation_ended"] == "window_elapsed"
    assert m["recovery_cycles_observed"] == 15 and max(_recovery_times(h)) < 30
    assert m["recovery_status"] == "recovery_timeout"


def test_recovery_window_elapsed_failing_is_not_recovered(h: Harness) -> None:
    h.on_health = lambda: setattr(h, "unhealthy_until", h.clock.now + 1000)
    result = _run(_experiment(duration=2))
    assert result["metrics"]["recovery_observation_ended"] == "window_elapsed"
    assert result["metrics"]["recovery_status"] == "not_recovered"


def test_recovery_window_is_configurable(h: Harness) -> None:
    h.on_health = lambda: setattr(h, "unhealthy_until", h.clock.now + 1000)
    exp = _experiment(duration=2)
    result = executor.node_execute_experiment({
        "experiments": [exp], "current_index": 0, "results": [], "api_base_url": API,
        "recovery_window_seconds": 10, "recovery_probe_interval_seconds": 1,
    })["results"][0]
    assert result["metrics"]["recovery_window_seconds"] == 10
    assert result["metrics"]["recovery_cycles_observed"] == 10


# ── Fault duration & deadline ────────────────────────────────

def test_deadline_passed_only_to_during_fault_probes(h: Harness) -> None:
    _run(_experiment(duration=6))
    inject_t = dict(h.events)["inject_toxic"]
    stages = [n for n, _ in h.events if n.startswith("probe")]
    during = [kw for n, kw in zip(stages, h.probe_kwargs) if n == "probe:fault"]
    clean = [kw for n, kw in zip(stages, h.probe_kwargs) if n == "probe:clean"]
    assert during and all(kw["deadline"] == inject_t + 6 for kw in during)
    assert all("deadline" not in kw for kw in clean)


def test_slow_probe_is_cut_at_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(monkeypatch, probe_cost=9.0)  # each request would hang for 9s
    _run(_experiment(duration=10))
    ev = dict(h.events)
    assert ev["health"] - ev["inject_toxic"] == pytest.approx(10.0)  # old behaviour: 18s
    assert ev["remove_toxic"] - ev["inject_toxic"] == pytest.approx(10.0)


# ── Toxic naming & cleanup escalation ────────────────────────

def test_toxic_names_are_owned_and_unique(h: Harness) -> None:
    r1, r2 = _run(_experiment(duration=0)), _run(_experiment(duration=0))
    assert r1["toxic_name"].startswith("stacktester-exp-redis-latency-01-")
    assert r1["toxic_name"] != r2["toxic_name"]
    assert executor.is_owned_toxic(r1["toxic_name"])
    assert not executor.is_owned_toxic("chaos-exp-redis-latency-01")
    assert not executor.is_owned_toxic("manual-latency")


def test_normal_cleanup_is_verified(h: Harness) -> None:
    result = _run(_experiment(duration=2))
    assert (result["cleanup_ok"], result["cleanup_method"], result["cleanup_verified"]) == (
        True, "normal", True)
    assert result["cleanup_errors"] == [] and h.toxics == []


def test_cleanup_escalates_to_forced_removal(h: Harness) -> None:
    h.fail_removes = 1
    h.unrelated_toxics = ["manual-latency"]
    result = _run(_experiment(duration=2))
    assert result["cleanup_ok"] is True and result["cleanup_method"] == "forced"
    assert result["cleanup_errors"] and "remove failed" in result["cleanup_errors"][0]
    assert h.toxics == [] and h.unrelated_toxics == ["manual-latency"]   # manual toxic kept
    assert "reset" not in h.names()
    assert result["error"] is None


def test_cleanup_escalates_to_guarded_reset(h: Harness) -> None:
    h.fail_removes = 2
    result = _run(_experiment(duration=2))
    assert result["cleanup_ok"] is True and result["cleanup_method"] == "reset"
    assert "reset" in h.names() and h.toxics == []


def test_reset_refused_when_unrelated_toxics_exist(h: Harness) -> None:
    h.fail_removes = 2
    h.unrelated_toxics = ["manual-latency"]
    result = _run(_experiment(duration=2))
    assert result["cleanup_ok"] is False and result["cleanup_method"] == "failed"
    assert "reset" not in h.names()
    assert h.unrelated_toxics == ["manual-latency"]
    assert any("reset refused" in e and "redis/manual-latency" in e for e in result["cleanup_errors"])
    assert "cleanup failed" in result["error"]
    assert result["resilience_assessment"]["dimension_evidence"]["recovery"]["available"] is False


def test_partition_cleanup_resets_when_reenable_keeps_failing(h: Harness) -> None:
    h.cleanup_error = httpx.ConnectError("flaky", request=httpx.Request("POST", "http://x"))
    result = _run(_experiment("partition", duration=2))
    assert any("still disabled" in e for e in result["cleanup_errors"])   # verification caught it
    assert result["cleanup_method"] == "reset" and h.enabled is True     # own partition: reset allowed


def test_partition_reset_refused_with_manual_toxics(h: Harness) -> None:
    h.cleanup_error = httpx.ConnectError("flaky", request=httpx.Request("POST", "http://x"))
    h.unrelated_toxics = ["manual-latency"]
    result = _run(_experiment("partition", duration=2))
    assert h.enabled is False and "reset" not in h.names()
    assert result["cleanup_ok"] is False and result["cleanup_method"] == "failed"


# ── Pre-flight & cooldown ────────────────────────────────────

def test_preflight_records_baseline_health(h: Harness) -> None:
    result = _run(_experiment(duration=0))
    bh = result["baseline_health"]
    assert bh["ready"] is True and bh["status"] == "healthy"
    assert bh["cooldown_waited_seconds"] == 0 and bh["open_circuit_breakers"] == []
    assert result["preflight_warning"] is None


def test_cooldown_measured_from_previous_cleanup(h: Harness) -> None:
    executor.node_execute_experiment({
        "experiments": [_experiment(duration=0)], "current_index": 0, "results": [],
        "api_base_url": API, "last_cleanup_monotonic": h.clock.now - 5,
    })
    assert h.clock.sleeps[0] == pytest.approx(15.0)
    assert h.events[0][0] == "preflight" and h.events[0][1] == pytest.approx(h.clock.sleeps[0] + 1000)


def test_preflight_waits_while_circuit_breaker_open(h: Harness) -> None:
    cb_open = {"status": "degraded", "checks": {"cb_postgres": {"state": "open"}}}
    cb_half = {"status": "healthy", "checks": {"cb_postgres": {"state": "half_open"}}}
    h.readiness = [(ServiceStatus.DEGRADED, cb_open), (ServiceStatus.HEALTHY, cb_open),
                   (ServiceStatus.HEALTHY, cb_half)]
    result = _run(_experiment(duration=0))
    assert h.names()[:4] == ["preflight", "preflight", "preflight", "probe:clean"]
    assert result["baseline_health"]["ready"] is True
    assert result["baseline_health"]["readiness_wait_seconds"] == pytest.approx(4.0)
    assert result["preflight_warning"] is None


def test_preflight_timeout_warns_but_runs(h: Harness) -> None:
    cb_open = {"status": "degraded", "checks": {"cb_postgres": {"state": "open"}}}
    h.readiness = [(ServiceStatus.DEGRADED, cb_open)] * 50
    result = _run(_experiment(duration=0))
    assert "inject_toxic" in h.names()
    assert result["baseline_health"]["ready"] is False
    assert "not ready after 30s" in result["preflight_warning"] and "postgres" in result["preflight_warning"]
    assert result["baseline_health"]["readiness_wait_seconds"] == pytest.approx(30.0)


def test_preflight_removes_leftover_owned_toxics_only(h: Harness) -> None:
    h.toxics = ["stacktester-exp-old-deadbeef"]
    h.unrelated_toxics = ["manual-latency"]
    result = _run(_experiment(duration=0))
    assert result["baseline_health"]["leftover_toxics_removed"] == ["stacktester-exp-old-deadbeef"]
    assert h.unrelated_toxics == ["manual-latency"]


# ── Final sweep ──────────────────────────────────────────────

def test_final_sweep_removes_owned_and_keeps_unrelated(h: Harness) -> None:
    h.toxics = ["stacktester-exp-x-1"]
    h.unrelated_toxics = ["manual-latency"]
    audit = executor.node_final_cleanup({"proxy_api_map": {"redis": "http://t1"}})["cleanup_audit"]
    assert h.toxics == [] and h.unrelated_toxics == ["manual-latency"]
    assert audit["fixed"] == ["http://t1/redis"] and audit["clean"] is True
    assert any("unrelated toxic(s) left untouched: manual-latency" in w for w in audit["warnings"])


def test_final_sweep_reenables_only_proxies_this_run_partitioned(h: Harness) -> None:
    h.enabled = False
    audit = executor.node_final_cleanup({"proxy_api_map": {"redis": "http://t1"}})["cleanup_audit"]
    assert h.enabled is False and audit["fixed"] == []
    assert any("not by this run" in w for w in audit["warnings"])
    audit = executor.node_final_cleanup({"proxy_api_map": {"redis": "http://t1"},
                                         "partitioned_proxies": [["http://t1", "redis"]]})["cleanup_audit"]
    assert h.enabled is True and audit["clean"] is True


def test_final_sweep_reports_unreachable_instance(h: Harness) -> None:
    h.toxiproxy_down = True
    audit = executor.node_final_cleanup({"proxy_api_map": {"redis": "http://t1"}})["cleanup_audit"]
    assert audit["clean"] is False and audit["instances"][0]["reachable"] is False


def test_final_cleanup_defaults_none_partitioned_proxies(h: Harness) -> None:
    audit = executor.node_final_cleanup({
        "proxy_api_map": {"redis": "http://t1"}, "partitioned_proxies": None,
    })["cleanup_audit"]
    assert audit["clean"] is True and audit["fixed"] == []


# ── Bandwidth payload ────────────────────────────────────────

def test_bandwidth_experiments_use_padded_payload_in_all_stages(h: Harness) -> None:
    exp = {**_experiment("bandwidth", duration=4), "latency_ms": None, "rate_kb": 10}
    result = _run(exp)
    assert h.probe_kwargs and all(kw.get("payload_bytes") == 4096 for kw in h.probe_kwargs)
    assert result["probe_payload_bytes"] == 4096


def test_other_faults_use_default_payload(h: Harness) -> None:
    result = _run(_experiment("latency", duration=4))
    assert all("payload_bytes" not in kw for kw in h.probe_kwargs)
    assert result["probe_payload_bytes"] is None


def test_graph_runs_cooldown_and_final_sweep(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor, "analyze_experiment",
                        lambda **kw: {"experiment_id": kw["experiment"].experiment_id,
                                      "rca_markdown": "stub", "report_path": ""})
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    exps = [_experiment("latency", duration=2), _experiment("partition", duration=2, target="postgres")]
    plan = {"summary": "p", "total_experiments": 2, "experiments": exps,
            "execution_order": [e["experiment_id"] for e in exps]}
    out = executor.build_executor_graph().invoke({
        "plan": plan, "api_base_url": API, "cooldown_seconds": 20,
        "proxy_api_map": {"redis": "http://t1", "postgres": "http://t2"}})
    first, second = out["report"]["results"]
    assert first["baseline_health"]["cooldown_waited_seconds"] == 0
    assert 0 < second["baseline_health"]["cooldown_waited_seconds"] <= 20
    assert out["report"]["cleanup_audit"]["clean"] is True
    assert [i["url"] for i in out["report"]["cleanup_audit"]["instances"]] == ["http://t1", "http://t2"]


@pytest.mark.parametrize("state,expected", [
    ({}, 20.0), ({"setting": None}, 20.0), ({"setting": 0}, 0), ({"setting": 7}, 7),
])
def test_state_value_or_default_only_replaces_missing_or_none(
    state: dict[str, Any], expected: float,
) -> None:
    assert executor._state_value_or_default(state, "setting", 20.0) == expected


def test_none_executor_settings_use_defaults(h: Harness) -> None:
    h.readiness = [(ServiceStatus.DEGRADED, {"status": "degraded"})] * 50
    exp = {**_experiment("bandwidth", duration=0), "rate_kb": 10}
    result = executor.node_execute_experiment({
        "experiments": [exp], "current_index": 0, "results": [], "api_base_url": API,
        "last_cleanup_monotonic": h.clock.now - 5,
        "cooldown_seconds": None, "preflight_timeout_seconds": None,
        "bandwidth_probe_payload_bytes": None, "recovery_window_seconds": None,
        "recovery_confirm_cycles": None, "recovery_probe_interval_seconds": None,
    })["results"][0]

    assert result["baseline_health"]["cooldown_waited_seconds"] == 15
    assert result["baseline_health"]["readiness_wait_seconds"] == 30
    assert "not ready after 30s" in result["preflight_warning"]
    assert result["probe_payload_bytes"] == 4096
    assert all(kw.get("payload_bytes") == 4096 for kw in h.probe_kwargs)
    assert result["metrics"]["recovery_window_seconds"] == 30
    assert result["metrics"]["recovery_observation_ended"] == "healthy"
    assert _recovery_times(h) == [0, 2, 4]


def test_explicit_executor_settings_are_preserved(h: Harness) -> None:
    h.readiness = [(ServiceStatus.DEGRADED, {"status": "degraded"})] * 20
    h.on_health = lambda: setattr(h, "unhealthy_until", h.clock.now + 1000)
    exp = {**_experiment("bandwidth", duration=0), "rate_kb": 10}
    result = executor.node_execute_experiment({
        "experiments": [exp], "current_index": 0, "results": [], "api_base_url": API,
        "last_cleanup_monotonic": h.clock.now - 5,
        "cooldown_seconds": 0, "preflight_timeout_seconds": 4,
        "bandwidth_probe_payload_bytes": 2048, "recovery_window_seconds": 8,
        "recovery_confirm_cycles": 2, "recovery_probe_interval_seconds": 1,
    })["results"][0]

    assert result["baseline_health"]["cooldown_waited_seconds"] == 0
    assert result["baseline_health"]["readiness_wait_seconds"] == 4
    assert "not ready after 4s" in result["preflight_warning"]
    assert result["probe_payload_bytes"] == 2048
    assert all(kw.get("payload_bytes") == 2048 for kw in h.probe_kwargs)
    assert result["metrics"]["recovery_window_seconds"] == 8
    assert result["metrics"]["recovery_cycles_observed"] == 8
    assert _recovery_times(h) == list(range(8))
