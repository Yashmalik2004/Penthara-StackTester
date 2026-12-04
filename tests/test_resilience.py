"""Deterministic tests for stacktester.resilience (no network, no LLM)."""
from __future__ import annotations

import copy
import json
import re
from typing import Any

import httpx
import pytest

from stacktester import analyzer, executor
from stacktester.resilience import (
    WEIGHTS,
    ResilienceClassification as RC,
    assess_resilience,
    classify,
)


# ── Builders ─────────────────────────────────────────────────

def stage(avg: float | None = 20.0, success: float | None = 100.0, total: int = 6,
          p95: float | None = None, samples: int | None = None, malformed: int = 0) -> dict:
    failed = None if success is None else round(total * (100 - success) / 100)
    return {
        "average_latency_ms": avg, "p95_latency_ms": p95 if p95 is not None else avg,
        "max_latency_ms": avg, "average_app_latency_ms": None,
        "success_rate": success, "error_rate": None if success is None else 100 - success,
        "total_requests": total, "successful_requests": None if failed is None else total - failed,
        "failed_requests": failed, "latency_samples": total if samples is None else samples,
        "malformed_entries": malformed,
    }


def metrics(base_avg: float | None = 20.0, during_avg: float | None = 21.0,
            rec_avg: float | None = 20.0, during_success: float = 100.0,
            recovery_status: str = "recovered", recovery_time: float | None = 0.3,
            **stage_overrides: Any) -> dict:
    inc = None if not base_avg or during_avg is None else (during_avg - base_avg) / base_avg * 100
    red = None if not during_avg or rec_avg is None else (during_avg - rec_avg) / during_avg * 100
    return {
        "baseline": stage(base_avg, **stage_overrides.get("baseline", {})),
        "during_fault": stage(during_avg, during_success, **stage_overrides.get("during_fault", {})),
        "recovery": stage(rec_avg, **stage_overrides.get("recovery", {})),
        "latency_increase_percent": None if inc is None else round(inc, 2),
        "latency_reduction_percent": None if red is None else round(red, 2),
        "recovery_time_seconds": recovery_time,
        "recovery_status": recovery_status,
    }


def health(status: str = "healthy", redis: str = "ok", postgres: str = "ok",
           cb_postgres: str = "closed") -> dict:
    return {"status": status, "checks": {
        "redis": redis, "postgres": postgres,
        "cb_redis": {"state": "closed"}, "cb_postgres": {"state": cb_postgres},
    }}


def result(m: dict | None = None, h: dict | None = None, status: str = "healthy",
           inject_ok: bool = True, cleanup_ok: bool = True, target: str = "redis") -> dict:
    return {"experiment_id": "e1", "target_service": target, "fault_type": "latency",
            "status": status, "health_response": health(status) if h is None else h,
            "inject_ok": inject_ok, "cleanup_ok": cleanup_ok,
            "metrics": metrics() if m is None else m}


# ── 1–4: availability & performance scenarios ────────────────

def test_perfectly_resilient_experiment() -> None:
    # 20 → 21ms (5% increase) triggers no target impact → containment unavailable
    a = assess_resilience(result(metrics(20, 21, 20)))
    assert (a.availability_score, a.performance_score, a.recovery_score) == (100, 100, 100)
    assert a.containment_score is None
    assert a.overall_score == 100.0
    assert a.classification == RC.RESILIENT


def test_high_latency_with_full_success_is_not_resilient() -> None:
    a = assess_resilience(result(metrics(18.19, 295.11, 14.61, recovery_time=0.395)))
    assert a.availability_score == 100           # requests all succeeded
    assert a.performance_score == 0              # ~1522% increase → >500% band
    assert a.recovery_score == 100
    assert a.containment_score == 100            # postgres unaffected
    assert a.overall_score == 70.0               # 40 + 0 + 20 + 10
    assert a.classification == RC.PARTIALLY_RESILIENT
    assert a.health_check_status == "healthy"    # preserved separately


@pytest.mark.parametrize("success,band", [(100, 100), (99.9, 80), (95, 80), (94.99, 60),
                                          (80, 60), (79.99, 30), (50, 30), (49.99, 0), (0, 0)])
def test_availability_bands(success: float, band: float) -> None:
    a = assess_resilience(result(metrics(during_success=success)))
    assert a.availability_score == band


def test_partial_request_failures() -> None:
    a = assess_resilience(result(metrics(20, 40, 20, during_success=83.33)))
    assert a.availability_score == 60
    assert a.performance_score == 60             # 100% increase
    assert a.classification == RC.PARTIALLY_RESILIENT
    assert a.dimension_evidence["availability"].evidence["during_fault_success_rate"] == 83.33


def test_severe_request_failures_and_complete_outage() -> None:
    severe = assess_resilience(result(metrics(20, 22, 20, during_success=33.33)))
    assert severe.availability_score == 0
    assert severe.classification != RC.RESILIENT

    outage = assess_resilience(result(metrics(20, 2.0, 20, during_success=0.0)))
    # fast-failing requests make latency look "better" — must not rescue the class
    assert outage.performance_score == 100
    assert outage.classification == RC.NON_RESILIENT
    assert any("complete outage" in o for o in outage.overrides_applied)


@pytest.mark.parametrize("increase,band", [(-50, 100), (10, 100), (10.01, 90), (25, 90),
                                           (50, 75), (100, 60), (200, 40), (500, 20), (500.01, 0)])
def test_performance_bands(increase: float, band: float) -> None:
    m = metrics()
    m["latency_increase_percent"] = increase
    assert assess_resilience(result(m)).performance_score == band


# ── 5–8: recovery ────────────────────────────────────────────

@pytest.mark.parametrize("seconds,band", [(0.2, 100), (1.0, 100), (3, 80), (5, 80),
                                          (10, 60), (15, 60), (40, 30)])
def test_recovery_time_bands(seconds: float, band: float) -> None:
    assert assess_resilience(result(metrics(recovery_time=seconds))).recovery_score == band


def test_slow_recovery_lowers_classification() -> None:
    a = assess_resilience(result(metrics(20, 21, 20, recovery_time=40)))
    # (100*.4 + 100*.3 + 30*.2) / 0.9 (containment unavailable)
    assert a.overall_score == pytest.approx(84.44, abs=0.01)
    assert a.classification == RC.PARTIALLY_RESILIENT


def test_recovery_not_achieved_blocks_resilient() -> None:
    a = assess_resilience(result(metrics(20, 21, 20, recovery_status="not_recovered",
                                         recovery_time=None)))
    assert a.recovery_score == 0
    assert a.classification != RC.RESILIENT


def test_recovery_undetermined_is_unavailable_and_blocks_resilient() -> None:
    a = assess_resilience(result(metrics(20, 21, 20, recovery_status="undetermined",
                                         recovery_time=None)))
    assert a.recovery_score is None
    assert "undetermined" in a.dimension_evidence["recovery"].reason_unavailable
    assert a.overall_score == 100.0              # re-normalised over availability+performance
    assert a.classification == RC.PARTIALLY_RESILIENT
    assert any("recovery status is 'undetermined'" in o for o in a.overrides_applied)


# ── 9–10: injection / cleanup failure ────────────────────────

def test_failed_fault_injection_is_not_applicable() -> None:
    a = assess_resilience(result(inject_ok=False))
    assert a.classification == RC.NOT_APPLICABLE
    assert a.overall_score is None
    assert all(getattr(a, f"{k}_score") is None for k in WEIGHTS)
    assert all(not d.available and d.reason_unavailable for d in a.dimension_evidence.values())


def test_cleanup_failure_highlighted_and_blocks_recovery() -> None:
    a = assess_resilience(result(metrics(20, 21, 20), cleanup_ok=False))
    assert a.recovery_score is None
    assert "cleanup failed" in a.dimension_evidence["recovery"].reason_unavailable.lower()
    assert any(w.startswith("CLEANUP FAILED") for w in a.warnings)
    assert a.classification != RC.RESILIENT


# ── 11–16: missing / insufficient evidence ───────────────────

def test_insufficient_baseline_is_inconclusive() -> None:
    for base in (None, 0.0):
        a = assess_resilience(result(metrics(base_avg=base)))
        assert a.performance_score is None
        assert "Baseline" in a.dimension_evidence["performance"].reason_unavailable
        assert a.classification == RC.INCONCLUSIVE and a.overall_score is None


def test_missing_metrics_is_inconclusive_not_perfect() -> None:
    r = result()
    r["metrics"] = None
    a = assess_resilience(r)
    assert a.classification == RC.INCONCLUSIVE
    assert a.performance_score is None and a.availability_score is None
    assert "Experiment metrics are missing." in a.warnings


def test_no_during_fault_requests_is_inconclusive() -> None:
    m = metrics()
    m["during_fault"] = stage(None, None, total=0)
    a = assess_resilience(result(m))
    assert a.availability_score is None
    assert a.classification == RC.INCONCLUSIVE


def test_missing_health_check_information() -> None:
    r = result(metrics(18, 300, 18), h={})
    r["status"] = None
    a = assess_resilience(r)
    assert a.availability_score == 100           # no adjustment, not a penalty
    assert a.containment_score is None
    assert "Health-check information is missing." in a.warnings
    assert a.health_check_status is None


def test_health_adjustments() -> None:
    m = metrics(18, 300, 18)
    deg = assess_resilience(result(m, status="degraded", h=health("degraded", redis="error: timeout")))
    assert deg.availability_score == 90
    failed = assess_resilience(result(m, status="failed", h={"error": "connection refused"}))
    assert failed.availability_score == 30


def test_insufficient_containment_evidence() -> None:
    no_impact = assess_resilience(result(metrics(20, 21, 20)))
    assert "No measurable impact" in no_impact.dimension_evidence["containment"].reason_unavailable
    only_target = assess_resilience(result(metrics(20, 300, 20),
                                           h={"status": "healthy", "checks": {"redis": "ok"}}))
    assert only_target.containment_score is None
    assert "unrelated" in only_target.dimension_evidence["containment"].reason_unavailable


def test_unrelated_dependency_failure() -> None:
    a = assess_resilience(result(metrics(20, 300, 20),
                                 h=health("degraded", postgres="error: connection refused")))
    assert a.containment_score == 50
    unrelated = a.dimension_evidence["containment"].evidence["unrelated_dependencies"]
    assert unrelated["postgres"]["impacted"] is True
    open_cb = assess_resilience(result(metrics(20, 300, 20), h=health(cb_postgres="open")))
    assert open_cb.containment_score == 50


def test_p95_insufficient_vs_sufficient_samples() -> None:
    weak = metrics(20, 22, 20, baseline={"p95": 20.0}, during_fault={"p95": 2000.0})
    a = assess_resilience(result(weak))
    ev = a.dimension_evidence["performance"].evidence
    assert ev["p95_used"] is False and ev["baseline_latency_samples"] == 6
    assert a.performance_score == 100            # 10% avg increase; weak P95 ignored
    assert any("P95 not used" in n for n in a.dimension_evidence["performance"].notes)

    strong = metrics(20, 22, 20, baseline={"p95": 20.0, "total": 20},
                     during_fault={"p95": 60.0, "total": 20})
    b = assess_resilience(result(strong))
    assert b.dimension_evidence["performance"].evidence["p95_used"] is True
    assert b.performance_score == pytest.approx(0.7 * 100 + 0.3 * 40)  # P95 +200% → 40


# ── 17–19: score, thresholds, overrides ──────────────────────

def test_weighted_score_calculation_all_dimensions() -> None:
    m = metrics(20, 50, 20, during_success=96, recovery_time=3)   # 150% → 40
    a = assess_resilience(result(m))
    assert (a.availability_score, a.performance_score, a.recovery_score, a.containment_score) == (
        80, 40, 80, 100)
    assert a.overall_score == pytest.approx(80 * .4 + 40 * .3 + 80 * .2 + 100 * .1)
    assert sum(WEIGHTS.values()) == pytest.approx(1.0)


@pytest.mark.parametrize("score,label", [(100, RC.RESILIENT), (85, RC.RESILIENT),
                                         (84.99, RC.PARTIALLY_RESILIENT), (60, RC.PARTIALLY_RESILIENT),
                                         (59.99, RC.NON_RESILIENT), (0, RC.NON_RESILIENT)])
def test_classification_thresholds(score: float, label: RC) -> None:
    assert classify(score) == label


def test_override_low_success_rate_cannot_be_resilient(monkeypatch: pytest.MonkeyPatch) -> None:
    # With default bands <50% success scores 0 availability and can't reach 85;
    # widen the band so the override itself is what is tested.
    from stacktester import resilience
    monkeypatch.setattr(resilience, "AVAILABILITY_BANDS", [(0.0, 100)])
    a = assess_resilience(result(metrics(20, 21, 20, during_success=40)))
    assert a.overall_score == 100.0
    assert a.classification == RC.PARTIALLY_RESILIENT
    assert any("success rate 40% < 50%" in o for o in a.overrides_applied)


def test_malformed_entries_warned() -> None:
    m = metrics(during_fault={"malformed": 2})
    assert any("2 malformed" in w for w in assess_resilience(result(m)).warnings)


# ── 20–22: serialization & integration ───────────────────────

def test_json_serialization_round_trip() -> None:
    a = assess_resilience(result(metrics(18, 300, 18)))
    data = json.loads(json.dumps(a.model_dump(mode="json")))
    assert data["classification"] == "PARTIALLY_RESILIENT"
    assert set(data["dimension_evidence"]) == set(WEIGHTS)
    assert type(a).model_validate(data) == a


def _run_node(monkeypatch: pytest.MonkeyPatch, inject_error: Exception | None = None) -> dict:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": "x", "latency_ms": 1.0})

    def inject(*a: Any) -> None:
        if inject_error:
            raise inject_error

    real_probe = executor.probe_service
    monkeypatch.setattr(executor, "_inject_toxic", inject)
    monkeypatch.setattr(executor, "_remove_toxic", lambda *a: None)
    monkeypatch.setattr(executor, "_check_health", lambda url: (
        executor.ServiceStatus.HEALTHY, health()))
    monkeypatch.setattr(executor, "probe_service", lambda url, svc, key: real_probe(
        url, svc, key, client=httpx.Client(transport=httpx.MockTransport(handler))))
    exp = {"experiment_id": "exp-redis-latency-01", "target_service": "redis",
           "fault_type": "latency", "duration_seconds": 0, "rationale": "r",
           "expected_impact": "e", "risk_level": "low", "rollback": "u", "latency_ms": 100}
    return executor.node_execute_experiment({
        "experiments": [exp], "current_index": 0, "results": [], "api_base_url": "http://api.test",
        "recovery_window_seconds": 0, "recovery_probe_interval_seconds": 0,  # real clock: no waits
    })["results"][0]


def test_integration_with_experiment_result(monkeypatch: pytest.MonkeyPatch) -> None:
    r = _run_node(monkeypatch)
    ra = r["resilience_assessment"]
    assert r["status"] == executor.ServiceStatus.HEALTHY            # health meaning preserved
    assert ra["health_check_status"] == "healthy"
    # duration 0 → no during-fault requests → evidence insufficient
    assert ra["classification"] == "INCONCLUSIVE"
    assert ra["availability_score"] is None
    json.dumps(r)
    executor.ExperimentResult(**json.loads(json.dumps(r)))


def test_integration_failed_injection(monkeypatch: pytest.MonkeyPatch) -> None:
    err = httpx.ConnectError("down", request=httpx.Request("POST", "http://t"))
    r = _run_node(monkeypatch, inject_error=err)
    assert r["resilience_assessment"]["classification"] == "NOT_APPLICABLE"


def test_integration_unmapped_proxy_has_assessment() -> None:
    exp = {"experiment_id": "x", "target_service": "kafka", "fault_type": "latency",
           "duration_seconds": 0, "rationale": "r", "expected_impact": "e",
           "risk_level": "low", "rollback": "u"}
    r = executor.node_execute_experiment({"experiments": [exp], "current_index": 0, "results": []})
    assert r["results"][0]["resilience_assessment"]["classification"] == "NOT_APPLICABLE"


class _FakeModel:
    def __init__(self, reply: str) -> None:
        self.reply, self.user = reply, ""

    def invoke(self, messages: list[Any]) -> Any:
        self.user = messages[1].content
        return type("R", (), {"content": self.reply})()


def test_analyzer_receives_assessment_without_recalculation() -> None:
    r = result(metrics(18.19, 295.11, 14.61, recovery_time=0.395))
    assessment = assess_resilience(r)
    # Tamper with one dimension score: the analyzer must pass it through, not recompute
    tampered = assessment.model_copy(update={"performance_score": 42.0})
    r["resilience_assessment"] = tampered.model_dump()

    reply = "\n".join(f"## {t}\nLLM text for {t}.\n" for t in analyzer.REQUIRED_SECTIONS)
    reply = reply.replace("LLM text for 11. Resilience Assessment.",
                          "| Overall | 99.99 |\nAvailability stayed intact.")
    model = _FakeModel(reply)
    exp = analyzer.ChaosExperiment(
        experiment_id="e1", target_service="redis", fault_type="latency", duration_seconds=6,
        rationale="r", expected_impact="e", risk_level="low", rollback="u", latency_ms=300)
    md = analyzer.generate_rca(exp, r, {"api": "log"}, model=model)

    block = re.search(r"## Resilience Assessment \(computed[^\n]*\n```json\n(.*?)\n```",
                      model.user, re.DOTALL)
    sent = json.loads(block.group(1))
    assert sent == tampered.model_dump(mode="json")
    assert sent["performance_score"] == 42.0                     # passed through verbatim
    sec11 = md.split("## 11. Resilience Assessment")[1]
    assert "| Performance | 42.00 | 30% | assessed |" in sec11
    assert "| **Overall** | **70.00** | | |" in sec11
    assert "Classification: **PARTIALLY_RESILIENT**" in sec11
    assert "Health-check status (reported separately): healthy" in sec11
    assert "Availability stayed intact." in sec11                 # LLM explanation kept
    assert analyzer.missing_sections(md) == []


def test_analyzer_handles_missing_assessment() -> None:
    r = result()
    r["resilience_assessment"] = None
    reply = "## 1. Executive Summary\nx\n"
    exp = analyzer.ChaosExperiment(
        experiment_id="e1", target_service="redis", fault_type="latency", duration_seconds=6,
        rationale="r", expected_impact="e", risk_level="low", rollback="u")
    md = analyzer.generate_rca(exp, r, {}, model=_FakeModel(reply))
    assert "## 11. Resilience Assessment" in md
    assert "Resilience assessment was not available" in md


def test_system_prompt_forbids_recalculation() -> None:
    p = " ".join(analyzer.RCA_SYSTEM_PROMPT.split())
    assert "## 11. Resilience Assessment" in analyzer.RCA_SYSTEM_PROMPT
    assert "never recalculate the overall or dimension scores" in p
    assert "never change the classification" in p
    assert "error rate is 0%" in p


# ── Methodology 1.1 ──────────────────────────────────────────

def test_methodology_version_is_1_1() -> None:
    assert assess_resilience(result()).methodology_version == "1.1"


def test_recovery_timeout_scores_30_and_caps_resilient() -> None:
    m = metrics(recovery_status="recovery_timeout", recovery_time=None)
    m.update(recovery_window_seconds=30.0, recovery_cycles_observed=15,
             recovery_observation_ended="window_elapsed")
    a = assess_resilience(result(m))
    rec = a.dimension_evidence["recovery"]
    assert a.recovery_score == 30.0 and rec.available
    assert rec.evidence["recovery_window_seconds"] == 30.0
    assert rec.evidence["recovery_observation_ended"] == "window_elapsed"
    # (100*.4 + 100*.3 + 30*.2) / 0.9 = 84.44 → PARTIALLY; the downgrade rule also applies
    assert a.classification == "PARTIALLY_RESILIENT"


def test_recovery_timeout_never_upgrades_to_resilient() -> None:
    m = metrics(recovery_status="recovery_timeout", recovery_time=None, during_avg=20.5)
    h = health(postgres="ok")
    a = assess_resilience(result(m, h))
    assert a.classification != "RESILIENT"


def test_windowed_not_recovered_still_scores_zero() -> None:
    m = metrics(recovery_status="not_recovered", recovery_time=None)
    m["recovery_window_seconds"] = 30.0
    rec = assess_resilience(result(m)).dimension_evidence["recovery"]
    assert rec.score == 0.0 and any("end of the recovery window" in n for n in rec.notes)


def _impacted_metrics() -> dict:
    return metrics(during_avg=60.0)  # 200% increase → target impact observed


def test_pre_existing_impairment_not_attributed_to_fault() -> None:
    during = health(status="degraded", cb_postgres="open")
    pre = {"body": health(status="degraded", cb_postgres="open"), "ready": False}
    r = {**result(_impacted_metrics(), during, status="degraded"), "baseline_health": pre}
    a = assess_resilience(r)
    row = a.dimension_evidence["containment"].evidence["unrelated_dependencies"]["postgres"]
    assert row["pre_existing"] is True and row["impacted"] is False
    assert a.containment_score == 100
    assert any("pre-flight" in n for n in a.dimension_evidence["containment"].notes)


def test_new_impairment_still_counts_with_clean_baseline_health() -> None:
    during = health(status="degraded", cb_postgres="open")
    pre = {"body": health(), "ready": True}
    r = {**result(_impacted_metrics(), during, status="degraded"), "baseline_health": pre}
    assert assess_resilience(r).containment_score == 50


def test_results_without_new_fields_score_as_before() -> None:
    during = health(status="degraded", cb_postgres="open")
    legacy = result(_impacted_metrics(), during, status="degraded")
    with_none = {**legacy, "baseline_health": None, "preflight_warning": None,
                 "cleanup_method": None}
    a, b = assess_resilience(legacy), assess_resilience(with_none)
    assert a.containment_score == b.containment_score == 50
    assert a.overall_score == b.overall_score and a.classification == b.classification


def test_new_operational_warnings_are_surfaced() -> None:
    m = metrics()
    m["during_fault"]["truncated_requests"] = 2
    r = {**result(m), "preflight_warning": "application not ready", "cleanup_method": "forced"}
    w = " | ".join(assess_resilience(r).warnings)
    assert "2 request(s) were cut short" in w
    assert "Pre-flight: application not ready" in w
    assert "'forced' escalation" in w
