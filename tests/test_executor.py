"""Tests for the three-stage (baseline → during fault → recovery) executor workflow.

No network or Docker: toxiproxy calls, health checks and probes are stubbed, and
``executor.time`` is replaced with a fake clock so timing is deterministic.
"""
from __future__ import annotations

import json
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
    """Stubs every external call and records an ordered event log."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, probe_cost: float = 0.5) -> None:
        self.clock = FakeTime()
        self.events: list[tuple[str, float]] = []
        self.probe_keys: list[str] = []
        self.probe_cost = probe_cost
        self.fault_active = False
        self.probe_error: Exception | None = None
        self.inject_error: Exception | None = None
        self.cleanup_error: Exception | None = None

        monkeypatch.setattr(executor, "time", self.clock)
        monkeypatch.setattr(executor, "probe_service", self._probe)
        monkeypatch.setattr(executor, "_inject_toxic", lambda *a: self._inject("inject_toxic"))
        monkeypatch.setattr(executor, "_disable_proxy", lambda *a: self._inject("disable_proxy"))
        monkeypatch.setattr(executor, "_remove_toxic", lambda *a: self._cleanup("remove_toxic"))
        monkeypatch.setattr(executor, "_enable_proxy", lambda *a: self._cleanup("enable_proxy"))
        monkeypatch.setattr(executor, "_check_health", self._health)

    def _log(self, name: str) -> None:
        self.events.append((name, self.clock.now))

    def _probe(self, url: str, service: str, key: str) -> dict[str, Any]:
        self._log("probe:fault" if self.fault_active else "probe:clean")
        self.probe_keys.append(key)
        self.clock.now += self.probe_cost
        if self.probe_error:
            raise self.probe_error
        return {"target_service": service, "key": key, "success": not self.fault_active,
                "observations": []}

    def _inject(self, name: str) -> None:
        self._log(name)
        if self.inject_error:
            raise self.inject_error
        self.fault_active = True

    def _cleanup(self, name: str) -> None:
        self._log(name)
        if self.cleanup_error:
            raise self.cleanup_error
        self.fault_active = False

    def _health(self, url: str) -> tuple[ServiceStatus, dict[str, Any]]:
        self._log("health")
        return ServiceStatus.DEGRADED, {"status": "degraded"}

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
    assert names[:inject_i] == ["probe:clean"] * 3                     # baseline before inject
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
        lambda url, svc, key: (h._log("probe"), real_probe(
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
    h.cleanup_error = httpx.ConnectError("toxiproxy down", request=httpx.Request("DELETE", "http://x"))
    result = _run(_experiment(duration=2))
    assert result["inject_ok"] is True
    assert result["cleanup_ok"] is False
    assert "cleanup failed" in result["error"]


def test_unprobeable_target_still_waits_and_cleans_up(h: Harness) -> None:
    exp = _experiment(duration=5, target="kafka")
    result = executor.node_execute_experiment({
        "experiments": [exp], "current_index": 0, "results": [],
        "api_base_url": API, "proxy_api_map": {"kafka": "http://toxi"},
    })["results"][0]
    assert result["probe_key"] is None
    assert result["observations"] == {"baseline": [], "during_fault": [], "recovery": []}
    assert h.clock.sleeps == [5]
    assert h.names() == ["inject_toxic", "health", "remove_toxic"]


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
