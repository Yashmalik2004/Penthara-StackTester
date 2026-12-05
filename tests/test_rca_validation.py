"""Deterministic RCA validation against the experiment evidence (no LLM calls)."""
from __future__ import annotations

import copy

import pytest
from typing import Any

from stacktester import analyzer
from stacktester.analyzer import REQUIRED_SECTIONS
from stacktester.rca_validation import FAILED, PASSED, PASSED_WITH_WARNINGS, validate_rca


def make_evidence(**over: Any) -> dict[str, Any]:
    """A Redis-latency experiment: degraded but available, recovered, PARTIALLY_RESILIENT 70.0."""
    ev = {
        "experiment_id": "exp-redis-latency-01",
        "target_service": "redis",
        "fault_type": "latency",
        "fault_configuration": {"parameters": {"latency_ms": 300, "jitter_ms": 10},
                                "duration_seconds": 30},
        "execution": {"inject_ok": True, "cleanup_ok": True, "actual_duration_seconds": 59.84},
        "timeline": [
            {"event": "experiment_started", "timestamp": "2026-12-04T05:46:44Z", "basis": "recorded"},
            {"event": "fault_removed", "timestamp": "2026-12-04T05:47:20Z", "basis": "recorded"},
        ],
        "metrics": {
            "baseline": {"average_latency_ms": 18.19, "p95_latency_ms": 30.5,
                         "success_rate": 100.0, "error_rate": 0.0},
            "during_fault": {"average_latency_ms": 625.4, "p95_latency_ms": 640.2,
                             "success_rate": 100.0, "error_rate": 0.0},
            "recovery": {"average_latency_ms": 14.61, "success_rate": 100.0, "error_rate": 0.0},
            "comparison": {"latency_increase_percent": 3338.21, "latency_reduction_percent": 97.66,
                           "recovery_status": "recovered", "recovery_time_seconds": 0.395},
        },
        "health_checks": {
            "pre_flight": {"status": "healthy", "checks": {"redis": "ok", "postgres": "ok"}},
            "post_fault": {"body": {"status": "healthy", "checks": {
                "redis": "ok", "postgres": "ok",
                "cb_redis": {"state": "closed"}, "cb_postgres": {"state": "closed"}}}},
        },
        "circuit_breaker_transitions": [],
        "probe_errors": {},
        "service_logs": {"services": {"postgres": {"entries": [
            "2026-12-04T05:46:50Z [info] checkpoint starting: time"]}}},
        "resilience_assessment": {
            "overall_score": 70.0, "classification": "PARTIALLY_RESILIENT",
            "availability_score": 100.0, "performance_score": 0.0, "recovery_score": 100.0,
            "containment_score": 100.0, "weights": {"availability": 0.4, "performance": 0.3,
                                                    "recovery": 0.2, "containment": 0.1}},
        "evidence_limitations": [],
    }
    ev.update(over)
    return ev


GOOD_BODIES = {
    "1. Executive Summary":
        "Experiment exp-redis-latency-01 injected 300 ms of latency into Redis. Requests stayed "
        "available but slowed sharply; the deterministic classification is PARTIALLY_RESILIENT.",
    "2. Experiment Configuration":
        "- Target service: redis (via toxiproxy-redis)\n- Fault type: latency (latency_ms=300, "
        "jitter_ms=10)\n- Configured duration: 30 s",
    "3. Performance Comparison": "| x | 999999 ms |",
    "4. Performance Impact":
        "Observed: average client latency rose from 18.19 ms to 625.4 ms (an increase of "
        "3338.21%). The during-fault error rate was 0.0% and the success rate stayed at 100%.",
    "5. Recovery Analysis":
        "Observed: recovery_status recovered, recovery_time_seconds 0.395 s; recovery average "
        "latency was 14.61 ms.",
    "6. Evidence from Logs and Health Checks":
        "Health checks for redis and postgres stayed ok; both circuit breakers stayed closed. "
        "Evidence limitations: none.",
    "7. Root Cause Analysis":
        "Supported: the added Redis latency (toxiproxy-redis) directly slowed every request "
        "(metrics: during_fault average_latency_ms 625.4). Hypothesis: GET and PUT are "
        "serialised on one connection.",
    "8. Affected Components": "Redis (directly) and the API (slower responses). PostgreSQL was unaffected.",
    "9. Recommendations": "Add a Redis read timeout aligned with the latency budget.",
    "10. Severity and Confidence": "Severity: MEDIUM. Confidence: HIGH.",
    "11. Resilience Assessment":
        "The overall score of 70.0 yields PARTIALLY_RESILIENT. The availability score of 100 "
        "reflects no failed requests; the performance score of 0.0 reflects the latency increase. "
        "A score of 85 or more would be needed for RESILIENT.",
}


def report(**changes: str) -> str:
    bodies = {**GOOD_BODIES, **changes}
    return "\n\n".join(f"## {t}\n{bodies[t]}" for t in REQUIRED_SECTIONS if bodies.get(t) is not None)


def run(md: str, ev: dict[str, Any] | None = None) -> dict[str, Any]:
    return validate_rca(md, md, ev or make_evidence(), REQUIRED_SECTIONS)


def codes(v: dict[str, Any], key: str = "errors") -> set[str]:
    return {i["check"] for i in v[key]}


# ── 11. correct scores pass ─────────────────────────────────

def test_consistent_report_passes() -> None:
    v = run(report())
    assert v["status"] == PASSED, v["errors"] + v["warnings"]
    assert {c["name"] for c in v["checks"]} >= {
        "experiment_id", "target_service", "fault_type", "classification", "scores",
        "recovery_status", "success_error_rates", "numeric_claims", "required_sections"}


# ── 12. wrong classification fails ──────────────────────────

def test_incorrect_classification_fails() -> None:
    v = run(report(**{"1. Executive Summary":
                      "Experiment exp-redis-latency-01 was classified as RESILIENT."}))
    assert v["status"] == FAILED
    assert "classification" in codes(v)


def test_wrong_overall_and_dimension_scores_fail() -> None:
    v = run(report(**{"11. Resilience Assessment":
                      "The overall score of 85.5 yields PARTIALLY_RESILIENT; availability score "
                      "of 40 and the performance score is 0.0. Rated 91/100."}))
    assert v["status"] == FAILED
    msgs = " ".join(i["message"] for i in v["errors"])
    assert "overall score 85.5" in msgs and "availability score 40" in msgs and "91/100" in msgs


# ── 13. recovery status ─────────────────────────────────────

def test_incorrect_recovery_status_is_detected() -> None:
    v = run(report(**{"5. Recovery Analysis": "The recovery_status was not_recovered."}))
    assert v["status"] == FAILED and "recovery_status" in codes(v)

    ev = make_evidence()
    ev["metrics"]["comparison"]["recovery_status"] = "not_recovered"
    v = run(report(**{"5. Recovery Analysis": "The application fully recovered after cleanup."}), ev)
    assert v["status"] == FAILED and "recovery_status" in codes(v)


def test_negated_recovery_statement_is_not_flagged() -> None:
    ev = make_evidence()
    ev["metrics"]["comparison"]["recovery_status"] = "not_recovered"
    v = run(report(**{"5. Recovery Analysis":
                      "Observed: recovery_status not_recovered; the system had not fully recovered "
                      "when the window ended."}), ev)
    assert "recovery_status" not in codes(v)


# ── availability / rates ────────────────────────────────────

def test_availability_contradiction_fails() -> None:
    ev = make_evidence()
    ev["metrics"]["during_fault"].update(success_rate=0.0, error_rate=100.0)
    v = run(report(**{"4. Performance Impact":
                      "During the fault, availability was 100% and no requests failed."}), ev)
    assert v["status"] == FAILED
    assert any("measured success_rate for during-fault is 0.0%" in i["message"] for i in v["errors"])


def test_service_failure_claim_without_evidence_fails() -> None:
    v = run(report(**{"8. Affected Components":
                      "PostgreSQL failed during the experiment and became unreachable."}))
    assert v["status"] == FAILED and "service_failure_claim" in codes(v)


def test_service_failure_claim_with_evidence_passes() -> None:
    ev = make_evidence(target_service="postgres", fault_type="partition")
    md = report(**{
        "2. Experiment Configuration": "- Target service: postgres\n- Fault type: partition",
        "8. Affected Components": "PostgreSQL was unreachable (toxiproxy-db proxy disabled)."})
    v = run(md, ev)
    assert "service_failure_claim" not in codes(v)


# ── 14. unsupported numbers ─────────────────────────────────

def test_unsupported_numeric_claims_are_flagged() -> None:
    v = run(report(**{"4. Performance Impact":
                      "P95 latency peaked at 987.65 ms while the average was 625.4 ms; "
                      "the error rate was 0.0%."}))
    assert v["status"] == PASSED_WITH_WARNINGS
    flagged = [i for i in v["warnings"] if i["check"] == "unsupported_numeric"]
    assert len(flagged) == 1 and "987.65 ms" in flagged[0]["message"]


def test_rounded_and_converted_values_are_accepted() -> None:
    v = run(report(**{"4. Performance Impact":
                      "Average latency rose from about 18 ms to roughly 0.63 s (625 ms)."}))
    assert "unsupported_numeric" not in codes(v, "warnings")


# ── 15. missing sections ────────────────────────────────────

def test_missing_sections_are_detected() -> None:
    md = report(**{"9. Recommendations": None, "10. Severity and Confidence": None})  # type: ignore[arg-type]
    v = run(md)
    assert v["status"] == FAILED
    assert {i["message"] for i in v["errors"] if i["check"] == "required_sections"} == {
        "Required section missing: 9. Recommendations",
        "Required section missing: 10. Severity and Confidence"}


def test_identity_checks() -> None:
    md = report(**{"1. Executive Summary": "Experiment exp-db-partition-05 targeted Redis.",
                   "2. Experiment Configuration": "- Target service: postgres\n- Fault type: bandwidth"})
    v = run(md)
    assert {"experiment_id", "target_service", "fault_type"} <= codes(v)


# ── 16–17. preserve text, never change scores ──────────────

class _Resp:
    def __init__(self, content: str) -> None:
        self.content = content


class _Model:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def invoke(self, messages: list[Any]) -> _Resp:
        return _Resp(self.reply)


def _analyzer_inputs() -> tuple[Any, dict[str, Any]]:
    from stacktester.executor import ExperimentResult
    from stacktester.resilience import assess_resilience
    from test_analyzer import EXPERIMENT, make_result
    result = make_result()
    result["resilience_assessment"] = assess_resilience(
        ExperimentResult(**result).model_dump(mode="json")).model_dump(mode="json")
    return EXPERIMENT, result


def test_failed_validation_preserves_the_llm_text_and_deterministic_scores() -> None:
    experiment, result = _analyzer_inputs()
    before = copy.deepcopy(result)
    actual = result["resilience_assessment"]
    wrong = "RESILIENT" if actual["classification"] != "RESILIENT" else "NON_RESILIENT"
    narrative = f"The experiment was classified as {wrong} with an overall score of 99.9."
    reply = report(**{"11. Resilience Assessment": narrative})

    gen = analyzer.generate_rca_detailed(experiment, result, {}, model=_Model(reply))

    assert gen.validation["status"] == FAILED
    assert narrative in gen.markdown                    # LLM claim kept, not silently rewritten
    assert gen.raw_markdown == reply
    sec11 = gen.markdown.split("## 11. Resilience Assessment")[1]
    assert f"Classification: **{actual['classification']}**" in sec11      # deterministic table
    assert f"| **Overall** | **{actual['overall_score']:.2f}** | | |" in sec11
    assert result == before                              # nothing in the stored result changed


def test_validation_never_modifies_markdown() -> None:
    md = report(**{"1. Executive Summary": "exp-other-99 was RESILIENT."})
    snapshot = md
    run(md)
    assert md == snapshot


# ── regressions found by dry-running the validator on stored reports ──

def test_rate_number_binds_to_its_own_keyword_and_quotes_end_sentences() -> None:
    ev = make_evidence()
    ev["metrics"]["during_fault"].update(success_rate=0.0, error_rate=100.0)
    ev["resilience_assessment"].update(classification="NON_RESILIENT", overall_score=22.0,
                                       availability_score=0.0)
    md = report(**{"1. Executive Summary": "Experiment exp-redis-latency-01 lost availability.",
                   "4. Performance Impact": "Requests failed while the fault was active.",
                   "11. Resilience Assessment":
                   'The overall score is 22.0, classified as "NON_RESILIENT." The availability '
                   "score is 0.0, indicating total unavailability during the fault, supported by "
                   "a 0.0% success rate and 100.0% error rate."})
    v = run(md, ev)
    assert "rates" not in codes(v) and "classification" not in codes(v), v["errors"]


def test_score_table_rows_are_not_rate_claims() -> None:
    md = report(**{"11. Resilience Assessment":
                   "| Availability | 100.00 | 40% | assessed |\n"
                   "The overall score of 70.0 yields PARTIALLY_RESILIENT."})
    assert "rates" not in codes(run(md))


def test_change_between_two_rates_in_one_sentence_is_not_an_error() -> None:
    ev = make_evidence()
    ev["metrics"]["during_fault"].update(success_rate=0.0, error_rate=100.0)
    md = report(**{"4. Performance Impact":
                   "During the fault the success rate dropped from 100.0% to 0.0%."})
    assert "rates" not in codes(run(md, ev))


# ── Classification consistency (deterministic engine is the source of truth) ──

def _with_class(classification: str, overall: float) -> dict[str, Any]:
    ev = make_evidence()
    ev["resilience_assessment"] = {**ev["resilience_assessment"], "classification": classification,
                                   "overall_score": overall}
    return ev


def test_partially_resilient_reported_as_resilient_fails() -> None:
    # The Redis bandwidth incident: 70/100, performance 0, healthy and recovered.
    v = run(report(**{"1. Executive Summary":
                      "Experiment exp-redis-latency-01 is RESILIENT because availability stayed "
                      "above 99% throughout the fault."}))
    assert v["status"] == FAILED
    msgs = [i["message"] for i in v["errors"] if i["check"] == "classification"]
    assert msgs and "RESILIENT" in msgs[0] and "PARTIALLY_RESILIENT" in msgs[0]


def test_non_resilient_reported_as_resilient_fails() -> None:
    ev = _with_class("NON_RESILIENT", 30.0)
    ev["resilience_assessment"]["availability_score"] = 0.0
    v = run(report(**{
        "1. Executive Summary":
            "Experiment exp-redis-latency-01 was classified as RESILIENT.",
        "11. Resilience Assessment": "The overall score of 30.0 yields NON_RESILIENT."}), ev)
    assert v["status"] == FAILED
    assert {"classification", "classification_consistency"} <= codes(v)


def test_resilient_reported_as_resilient_passes() -> None:
    ev = _with_class("RESILIENT", 90.0)
    ev["resilience_assessment"]["performance_score"] = 75.0
    v = run(report(**{
        "1. Executive Summary": "Experiment exp-redis-latency-01 injected 300 ms of latency into "
                                "Redis; the deterministic classification is RESILIENT.",
        "11. Resilience Assessment": "The overall score of 90.0 yields RESILIENT. The availability "
                                    "score of 100 reflects no failed requests; the performance "
                                    "score of 75.0 reflects the latency increase."}), ev)
    assert v["status"] == PASSED, v["errors"] + v["warnings"]


def test_healthy_health_check_does_not_make_the_experiment_resilient() -> None:
    v = run(report(**{"1. Executive Summary":
                      "Experiment exp-redis-latency-01 ended with a healthy final health check, "
                      "so the experiment was resilient; it is PARTIALLY_RESILIENT on paper."}))
    assert v["status"] == FAILED and "health_inference" in codes(v)


def test_successful_recovery_does_not_imply_overall_resilience() -> None:
    v = run(report(**{"5. Recovery Analysis":
                      "Observed: recovery_status recovered, recovery_time_seconds 0.395 s, which "
                      "shows the system is resilient."}))
    assert v["status"] == FAILED and "health_inference" in codes(v)

    # Stating recovery and the classification separately is correct.
    ok = run(report(**{"5. Recovery Analysis":
                       "Observed: recovery_status recovered, recovery_time_seconds 0.395 s. Redis "
                       "recovered fully, but the experiment remains PARTIALLY_RESILIENT because "
                       "the performance score is 0.0."}))
    assert ok["status"] == PASSED, ok["errors"] + ok["warnings"]


def test_executive_summary_and_final_assessment_cannot_disagree() -> None:
    ev = _with_class("NON_RESILIENT", 30.0)
    v = run(report(**{
        "1. Executive Summary": "Experiment exp-redis-latency-01 is NON_RESILIENT.",
        "11. Resilience Assessment": "The overall score of 30.0 yields PARTIALLY_RESILIENT."}), ev)
    assert v["status"] == FAILED
    consistency = [i for i in v["errors"] if i["check"] == "classification_consistency"]
    assert consistency and "Executive Summary states NON_RESILIENT" in consistency[0]["message"]

    v = run(report(**{"11. Resilience Assessment":
                      "Availability and recovery were strong. The performance score of 0.0 "
                      "reflects the latency increase."}))
    assert "classification_consistency" in codes(v, "warnings")


@pytest.mark.parametrize("sentence", [
    "Experiment exp-redis-latency-01 is PARTIALLY_RESILIENT, not RESILIENT, despite the healthy "
    "final health check.",
    "Experiment exp-redis-latency-01 is PARTIALLY_RESILIENT; it would have been RESILIENT only "
    "with a higher performance score.",
    "Experiment exp-redis-latency-01 is PARTIALLY_RESILIENT. A higher performance score is "
    "required for RESILIENT.",
    "Experiment exp-redis-latency-01 is PARTIALLY_RESILIENT. The engine distinguishes RESILIENT, "
    "PARTIALLY_RESILIENT and NON_RESILIENT outcomes.",
    "Experiment exp-redis-latency-01 is PARTIALLY_RESILIENT rather than NON_RESILIENT because no "
    "request failed.",
    "Experiment exp-redis-latency-01 is PARTIALLY_RESILIENT; the final health check was healthy "
    "and Redis recovered, but neither decides the classification.",
])
def test_explanatory_references_to_other_classifications_pass(sentence: str) -> None:
    v = run(report(**{"1. Executive Summary": sentence}))
    assert v["status"] == PASSED, v["errors"] + v["warnings"]


def test_existing_valid_report_still_passes_with_new_checks() -> None:
    v = run(report())
    assert v["status"] == PASSED, v["errors"] + v["warnings"]
    names = {c["name"]: c["status"] for c in v["checks"]}
    assert names["classification_consistency"] == "passed" and names["health_inference"] == "passed"
    # Earlier checks are all still present.
    assert {"experiment_id", "target_service", "fault_type", "scores", "recovery_status",
            "success_error_rates", "numeric_claims", "required_sections"} <= set(names)
