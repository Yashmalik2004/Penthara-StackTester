"""Tests for metrics integration in the RCA analyzer (LLM and docker are mocked)."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from stacktester import analyzer, executor
from stacktester.analyzer import (
    REQUIRED_SECTIONS,
    RCA_SYSTEM_PROMPT,
    analyze_experiment,
    extract_metrics,
    format_performance_table,
    generate_rca,
    missing_sections,
    summarize_probe_errors,
)
from stacktester.metrics import calculate_experiment_metrics
from stacktester.models import ResilienceTest

T0 = "2026-01-01T12:00:00+00:00"


# ── Fixtures / fakes ─────────────────────────────────────────

class FakeResponse:
    def __init__(self, content: Any) -> None:
        self.content = content


class FakeModel:
    """Captures the messages sent to the LLM and returns canned markdown."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[list[Any]] = []

    def invoke(self, messages: list[Any]) -> FakeResponse:
        self.calls.append(messages)
        return FakeResponse(self.reply)

    @property
    def system(self) -> str:
        return self.calls[-1][0].content

    @property
    def user(self) -> str:
        return self.calls[-1][1].content


def full_report(section3_body: str = "| Metric | Baseline |\n|---|---|\n| Avg | 123456.78 ms |") -> str:
    """A well-formed LLM reply; section 3 contains a deliberately wrong number."""
    parts = []
    for title in REQUIRED_SECTIONS:
        body = section3_body if title.startswith("3.") else f"Content for {title}."
        parts.append(f"## {title}\n{body}\n")
    return "\n".join(parts)


def _req(method: str, ms: float, ok: bool = True, app: float | None = None,
         err_type: str | None = None, err: str | None = None, status: int | None = 200,
         ts: str = T0) -> dict:
    return {"method": method, "target_service": "redis", "endpoint": "/kv/k", "key": "k",
            "success": ok, "status_code": status, "response_time_ms": ms,
            "app_latency_ms": app, "value_matches": None, "error_type": err_type,
            "error": err, "timestamp": ts}


def _cycle(*reqs: dict) -> dict:
    return {"target_service": "redis", "key": "k", "success": all(r["success"] for r in reqs),
            "observations": list(reqs)}


EXPERIMENT = ResilienceTest(
    experiment_id="exp-redis-latency-01", target_service="redis", fault_type="latency",
    duration_seconds=6, rationale="test redis latency", expected_impact="slower",
    risk_level="low", rollback="remove toxic", latency_ms=300, jitter_ms=10,
)


def make_result(with_metrics: bool = True) -> dict[str, Any]:
    """An ExperimentResult-shaped dict with real, metrics-module-computed numbers."""
    observations = {
        "baseline": [_cycle(_req("PUT", 20.0, app=4.0), _req("GET", 10.0, app=2.0))] * 3,
        "during_fault": [
            _cycle(_req("PUT", 320.0, app=305.0), _req("GET", 310.0, app=301.0)),
            _cycle(_req("PUT", 3000.0, ok=False, status=503, err_type="http_error",
                        err="HTTP 503: redis unavailable: Timeout reading from socket"),
                   _req("GET", 3000.0, ok=False, status=503, err_type="http_error",
                        err="HTTP 503: redis unavailable: Timeout reading from socket")),
        ],
        "recovery": [_cycle(_req("PUT", 18.0, app=3.0, ts="2026-01-01T12:00:01+00:00"),
                            _req("GET", 9.0, app=1.0, ts="2026-01-01T12:00:01.020+00:00"))] * 3,
    }
    result = executor.ExperimentResult(
        experiment_id=EXPERIMENT.experiment_id, target_service="redis", fault_type="latency",
        status=executor.ServiceStatus.HEALTHY,
        health_response={"status": "healthy", "checks": {"redis": "ok"}},
        probe_key="k", observations=observations, inject_ok=True, cleanup_ok=True,
        cleanup_completed_at=T0,
        metrics=calculate_experiment_metrics(observations, inject_ok=True,
                                             cleanup_completed_at=T0) if with_metrics else None,
    ).model_dump()  # same (non-JSON-mode) dump the executor stores in state
    return result


def _metrics_json_from_prompt(user_msg: str) -> Any:
    m = re.search(r"## Experiment Metrics[^\n]*\n```json\n(.*?)\n```", user_msg, re.DOTALL)
    assert m, "metrics JSON block not found in analyzer input"
    return json.loads(m.group(1))


LOGS = {"api": "api-1 | ERROR api: redis GET failed after retries: Timeout reading from socket",
        "redis": "redis-1 | Ready to accept connections"}


# ── 1–4: structured metrics reach the analyzer ───────────────

def test_analyzer_receives_structured_metrics_unchanged() -> None:
    result = make_result()
    model = FakeModel(full_report())
    generate_rca(EXPERIMENT, result, LOGS, model=model)

    sent = _metrics_json_from_prompt(model.user)
    expected = executor.ExperimentResult(**result).model_dump(mode="json")["metrics"]
    assert sent == expected                       # exact values, no re-derivation


def test_all_stages_and_stage_fields_in_input() -> None:
    model = FakeModel(full_report())
    generate_rca(EXPERIMENT, make_result(), LOGS, model=model)
    sent = _metrics_json_from_prompt(model.user)
    fields = {"average_latency_ms", "p95_latency_ms", "max_latency_ms", "average_app_latency_ms",
              "success_rate", "error_rate", "total_requests", "successful_requests",
              "failed_requests", "latency_samples", "malformed_entries"}
    for stage in ("baseline", "during_fault", "recovery"):
        assert fields <= set(sent[stage])
    assert sent["during_fault"]["error_rate"] == 50.0
    assert sent["during_fault"]["total_requests"] == 4


def test_comparison_and_recovery_metrics_in_input() -> None:
    result = make_result()
    model = FakeModel(full_report())
    generate_rca(EXPERIMENT, result, LOGS, model=model)
    sent = _metrics_json_from_prompt(model.user)
    m = result["metrics"]
    assert sent["latency_increase_percent"] == m["latency_increase_percent"]
    assert sent["latency_reduction_percent"] == m["latency_reduction_percent"]
    assert sent["recovery_status"] == "recovered"
    assert sent["recovery_time_seconds"] == m["recovery_time_seconds"] == pytest.approx(1.029)
    assert "Recovery status: recovered" in model.user
    assert "Recovery time: 1.03 s" in model.user


def test_input_contains_config_health_and_probe_errors() -> None:
    model = FakeModel(full_report())
    generate_rca(EXPERIMENT, make_result(), LOGS, model=model)
    u = model.user
    assert "Parameters: latency_ms=300, jitter_ms=10" in u
    assert "Duration: 6s" in u
    assert "Observed status: healthy" in u            # enum rendered as its value
    assert '"redis": "ok"' in u
    assert "Timeout reading from socket" in u           # actual probe error passed through
    errors = summarize_probe_errors(make_result())
    assert set(errors) == {"during_fault"}
    assert [e["count"] for e in errors["during_fault"]] == [1, 1]  # PUT and GET grouped separately
    assert {e["method"] for e in errors["during_fault"]} == {"PUT", "GET"}


# ── 5–6: missing metrics, no invented values ─────────────────

@pytest.mark.parametrize("metrics_value", [None, "garbage", {"baseline": "not-a-dict"}])
def test_missing_or_malformed_metrics_do_not_crash(metrics_value: Any) -> None:
    result = make_result()
    result["metrics"] = metrics_value
    model = FakeModel(full_report())
    md = generate_rca(EXPERIMENT, result, LOGS, model=model)
    assert _metrics_json_from_prompt(model.user) is None
    assert "Metrics were not available" in md
    assert "123456.78" not in md


def test_result_without_metrics_key() -> None:
    result = make_result()
    del result["metrics"]
    del result["observations"]
    assert extract_metrics(result) is None
    assert summarize_probe_errors(result) == {}
    md = generate_rca(EXPERIMENT, result, LOGS, model=FakeModel(full_report()))
    assert "| Average latency (client) | N/A | N/A | N/A |" in md


def test_unavailable_values_render_as_na_not_zero() -> None:
    m = calculate_experiment_metrics(
        {"baseline": [], "during_fault": [], "recovery": []},
        inject_ok=False, cleanup_completed_at=None,
    ).model_dump(mode="json")
    table = format_performance_table(m)
    assert "| Average latency (client) | N/A | N/A | N/A |" in table
    assert "| Success rate | N/A | N/A | N/A |" in table
    assert "| Total requests | 0 | 0 | 0 |" in table   # 0 requests is a real measurement
    assert "Recovery status: not_applicable" in table
    assert "Recovery time: N/A" in table
    assert "Latency increase during fault: N/A" in table


def test_report_table_uses_measured_values_not_llm_numbers() -> None:
    result = make_result()
    md = generate_rca(EXPERIMENT, result, LOGS, model=FakeModel(full_report()))
    assert "123456.78" not in md                       # LLM's invented number removed
    b = result["metrics"]["baseline"]
    assert f"| Average latency (client) | {b['average_latency_ms']:.2f} ms |" in md
    assert md.count("## 3. Performance Comparison") == 1


def test_table_inserted_when_llm_omits_section_3() -> None:
    reply = "\n".join(f"## {t}\nx\n" for t in REQUIRED_SECTIONS if not t.startswith("3."))
    md = generate_rca(EXPERIMENT, make_result(), LOGS, model=FakeModel(reply))
    assert md.index("## 3. Performance Comparison") < md.index("## 4. Performance Impact")
    assert missing_sections(md) == []


# ── 7: required sections & prompt content ────────────────────

def test_required_sections_validation() -> None:
    assert missing_sections(full_report()) == []
    partial = "## 1. Executive Summary\nx\n## 7. Root Cause Analysis\ny\n"
    assert "10. Severity and Confidence" in missing_sections(partial)
    assert "1. Executive Summary" not in missing_sections(partial)


def test_system_prompt_has_structure_and_evidence_rules() -> None:
    for title in REQUIRED_SECTIONS:
        assert f"## {title}" in RCA_SYSTEM_PROMPT
    for phrase in ["Never fabricate", "source of truth", "connection pool exhaustion",
                   "circuit breaker", "HTTP 200", "cannot be conclusively determined",
                   "discrepancy", "not_recovered", "Hypothesis"]:
        assert phrase in " ".join(RCA_SYSTEM_PROMPT.split()), phrase


# ── 8: client vs application latency ────────────────────────

def test_client_and_app_latency_kept_distinct() -> None:
    result = make_result()
    md = generate_rca(EXPERIMENT, result, LOGS, model=FakeModel(full_report()))
    b = result["metrics"]["baseline"]
    assert b["average_latency_ms"] == 15.0 and b["average_app_latency_ms"] == 3.0
    assert "| Average latency (client) | 15.00 ms |" in md
    assert "| Average application latency | 3.00 ms |" in md
    assert "CLIENT-SIDE" in RCA_SYSTEM_PROMPT and "BY THE APPLICATION" in RCA_SYSTEM_PROMPT


# ── 9–10: logs and error handling still work ─────────────────

def test_logs_reach_prompt_and_are_truncated() -> None:
    model = FakeModel(full_report())
    generate_rca(EXPERIMENT, make_result(), LOGS, model=model)
    assert "=== api ===" in model.user and "redis GET failed after retries" in model.user

    big = {"api": "A" * 20000, "redis": "tail-marker"}
    generate_rca(EXPERIMENT, make_result(), big, model=model)
    logs_block = model.user.split("## Service Logs")[1]
    assert "tail-marker" in logs_block and logs_block.count("A") <= 12000


def test_collect_docker_logs_handles_missing_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_docker(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", no_docker)
    logs = analyzer.collect_docker_logs(services=["api"])
    assert logs == {"api": "(docker compose not found on PATH)"}


def test_analyze_experiment_saves_report_with_metrics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(analyzer, "collect_docker_logs", lambda **k: LOGS)
    out = analyze_experiment(EXPERIMENT, make_result(), model=FakeModel(full_report()),
                             reports_dir=tmp_path)
    saved = Path(out["report_path"]).read_text(encoding="utf-8")
    assert "| Average latency (client) | 15.00 ms |" in saved
    assert out["missing_sections"] == []
    assert out["experiment_id"] == EXPERIMENT.experiment_id


def test_non_string_llm_content_does_not_crash() -> None:
    md = generate_rca(EXPERIMENT, make_result(), LOGS,
                      model=FakeModel([{"type": "text", "text": "x"}]))  # type: ignore[arg-type]
    assert "## 3. Performance Comparison" in md


def test_executor_has_no_analyzer_dependency() -> None:
    """Execution and analysis are separate: the executor cannot start the LLM."""
    import inspect

    assert not hasattr(executor, "analyze_experiment") and not hasattr(executor, "node_analyze")
    assert "stacktester.analyzer" not in inspect.getsource(executor)


# ── 11: executor → saved evidence wiring ─────────────────────

def test_collect_evidence_saves_this_experiments_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from stacktester import evidence as evidence_mod

    windows: list[Any] = []

    def fake_collect(window: Any, **kw: Any) -> Any:
        windows.append(window)
        inside = evidence_mod.iso(window.since + (window.until - window.since) / 2)
        return evidence_mod.log_evidence_from_text(
            {"api": f"{inside} ERROR redis timeout"}, window=window)

    monkeypatch.setattr(evidence_mod, "collect_window_logs", fake_collect)
    other = make_result()
    other["experiment_id"] = "previous-exp"
    mine = make_result()
    out = executor.node_collect_evidence({
        "results": [other, mine], "current_index": 0,
        "experiments": [EXPERIMENT.model_dump()], "evidence": [],
    })
    assert out["current_index"] == 1 and "analyses" not in out
    assert out["evidence"][0]["experiment_id"] == mine["experiment_id"]
    assert windows[0].since == evidence_mod.experiment_window(mine).since
    saved = out["evidence"][0]["logs"]
    assert saved["services"]["api"]["lines"][0][1] == "ERROR redis timeout"


def test_collect_evidence_failure_never_aborts_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from stacktester import evidence as evidence_mod

    def boom(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("docker unavailable")
    monkeypatch.setattr(evidence_mod, "collect_window_logs", boom)
    out = executor.node_collect_evidence({
        "results": [make_result()], "current_index": 0,
        "experiments": [EXPERIMENT.model_dump()]})
    assert out["current_index"] == 1
    assert "docker unavailable" in out["evidence"][0]["logs"]["limitations"][0]


def test_analysis_uses_saved_logs_without_docker_and_reports_stages(tmp_path: Path) -> None:
    from stacktester import evidence as evidence_mod

    result = make_result()
    window = evidence_mod.experiment_window(result)
    inside = evidence_mod.iso(window.since + (window.until - window.since) / 2)
    saved = evidence_mod.log_evidence_to_dict(evidence_mod.log_evidence_from_text(
        {"api": f"{inside} ERROR redis timeout"}, window=window))
    assert saved["services"]["api"]["lines"]
    saved = json.loads(json.dumps(saved))                      # as read back from the run file

    def no_docker(*a: Any, **kw: Any) -> Any:
        raise AssertionError("saved evidence must be used; Docker must not be read")

    stages: list[str] = []
    out = analyze_experiment(EXPERIMENT, result, model=FakeModel(full_report()),
                             reports_dir=tmp_path, log_runner=no_docker,
                             saved_logs=saved, progress=stages.append)
    assert out["status"] == "completed"
    assert stages == list(analyzer.ANALYSIS_STAGES)
    assert out["evidence_summary"]["log_window"]["applied"] is True


# ── Methodology 1.1 additions ────────────────────────────────

def test_prompt_defines_recovery_timeout() -> None:
    from stacktester.analyzer import RCA_SYSTEM_PROMPT as SYSTEM_PROMPT
    assert "recovery_timeout" in SYSTEM_PROMPT
    assert '"recovery_timeout",' in SYSTEM_PROMPT.split("10. Never describe")[1][:80]


def test_recovery_window_line_only_for_windowed_results() -> None:
    from stacktester.analyzer import format_performance_table as build_performance_table
    legacy = {"baseline": {}, "during_fault": {}, "recovery": {}, "recovery_status": "recovered"}
    assert "Recovery observation" not in build_performance_table(legacy)
    windowed = {**legacy, "recovery_window_seconds": 30.0, "recovery_cycles_observed": 9,
                "recovery_observation_ended": "healthy"}
    assert ("- Recovery observation: 9 cycle(s) within a 30.00 s window, ended: healthy"
            in build_performance_table(windowed))


# ── Deterministic classification is authoritative in the prompt ──

@pytest.mark.parametrize("classification", ["RESILIENT", "PARTIALLY_RESILIENT", "NON_RESILIENT"])
def test_prompt_states_the_supplied_classification_first(classification: str) -> None:
    from stacktester.resilience import assess_resilience

    result = make_result()
    assessment = assess_resilience(result).model_dump(mode="json")
    assessment["classification"] = classification          # whatever the engine computed
    result["resilience_assessment"] = assessment
    model = FakeModel(full_report())
    generate_rca(EXPERIMENT, result, LOGS, model=model)

    user = model.user
    assert user.startswith("## Authoritative Resilience Classification")
    head = user.split("\n## Experiment Configuration", 1)[0]
    assert f"- Classification: {classification}\n" in head
    assert "does not decide the classification" in head
    # The authoritative verdict precedes the health-check evidence.
    assert user.index("Authoritative Resilience Classification") < user.index("## Execution Result and Health Check")


def test_system_prompt_forbids_independent_classification_without_hardcoding_one() -> None:
    p = analyzer.RCA_SYSTEM_PROMPT
    assert "RESILIENCE CLASSIFICATION RULES" in p
    assert "Never assign, infer, upgrade, downgrade or rename it yourself" in p
    assert "NOT evidence that\n   the experiment is RESILIENT" in p
    assert "Service recovery is a separate dimension" in p
    assert "Executive Summary and in the\n   Resilience Assessment" in p
    # Rules are generic: no experiment-specific verdict is baked in.
    assert "PARTIALLY_RESILIENT because" not in p and "70/100" not in p
    assert analyzer.PROMPT_VERSION == "2.2"


def test_prompt_without_assessment_forbids_inventing_a_classification() -> None:
    block = analyzer.authoritative_classification_block(None)
    assert "Do not assign a classification" in block
