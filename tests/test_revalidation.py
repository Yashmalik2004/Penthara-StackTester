"""Re-validating an existing RCA report with the current deterministic validator.

Only validation metadata may change: no LLM call, no executor, no Docker, and the
report text, result, metrics, scores, evidence and generation metadata stay identical.
"""
from __future__ import annotations

import copy
import json
import threading
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from stacktester import analyzer as analyzer_mod  # noqa: E402
from stacktester import evidence as evidence_mod  # noqa: E402
from stacktester import executor as executor_mod  # noqa: E402
from stacktester import llm_config  # noqa: E402
from stacktester import rca_validation  # noqa: E402
from stacktester.analyzer import REQUIRED_SECTIONS  # noqa: E402
from stacktester.server import store as store_mod  # noqa: E402
from stacktester.server.app import create_app  # noqa: E402
from stacktester.server.config import Settings  # noqa: E402
from stacktester.server.store import Store  # noqa: E402
from test_server import FakeExecutorGraph, run_one, settings  # noqa: E402,F401

OLD_V1_0_FAILED = {
    "status": "failed", "validator_version": "1.0", "validated_at": "2026-12-05T14:51:52+00:00",
    "checks": [{"name": "classification", "status": "failed"}],
    "errors": [{"check": "classification", "severity": "error",
                "message": "Report states classification RESILIENT; the deterministic classification is "
                           "PARTIALLY_RESILIENT.", "excerpt": "…not classified as resilient…"}],
    "warnings": [],
}
GENERATION_META = {"provider": "openai", "model": "gpt-4o-mini", "temperature": 0.3, "prompt_version": "2.1",
                   "validator_version": "1.0", "validation_status": "failed", "source": "dashboard",
                   "generated_at": "2026-12-05T14:51:52+00:00", "response_id": "chatcmpl-test"}


@pytest.fixture()
def client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


def report_text(eid: str, classification: str, summary_extra: str = "") -> str:
    bodies = {
        "1. Executive Summary":
            f"Experiment {eid} injected latency into Redis. The deterministic classification is "
            f"{classification}. {summary_extra}".strip(),
        "2. Experiment Configuration": "- Target service: redis\n- Fault type: latency\n- Configured duration: 5 s",
        "3. Performance Comparison": "| table |",
        "4. Performance Impact": "Requests slowed during the fault.",
        "5. Recovery Analysis": "Recovery is described by the recovery metrics.",
        "6. Evidence from Logs and Health Checks": "Evidence limitations: none.",
        "7. Root Cause Analysis": "Supported: the injected Redis latency slowed requests.",
        "8. Affected Components": "Redis and the API.",
        "9. Recommendations": "Add a Redis read timeout aligned with the latency budget.",
        "10. Severity and Confidence": "Severity: MEDIUM. Confidence: HIGH.",
        "11. Resilience Assessment":
            f"The classification is {classification}. The health-check status was reported as healthy, "
            "but the experiment is not classified as resilient due to the performance issues observed."
            if classification != "RESILIENT" else f"The classification is {classification}.",
    }
    return "\n\n".join(f"## {t}\n{bodies[t]}" for t in REQUIRED_SECTIONS)


def seed_report(client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
                markdown: str | None = None, *, validation: dict | None = OLD_V1_0_FAILED,
                keep_evidence: bool = True) -> dict[str, Any]:
    """Execute one (fake) experiment, then store a completed RCA as an earlier version would have."""
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    rid = run_one(client)
    store = Store(settings)
    run, result = store.get_record(rid)
    eid = result["experiment_id"]
    classification = result["resilience_assessment"]["classification"]
    md = markdown or report_text(eid, classification)

    def put(r: dict[str, Any]) -> None:
        record = {"status": "completed", "rca_markdown": md, "report_path": f"reports/stacktester_report_{eid}.md",
                  "missing_sections": [], "generated_at": "2026-12-05T14:51:52+00:00", "source": "dashboard",
                  "analyzer": copy.deepcopy(GENERATION_META), "raw_llm_output": md}
        if validation is not None:
            record.update(validation=copy.deepcopy(validation), validation_status=validation["status"])
        r.setdefault("analyses", {})[eid] = record
        if not keep_evidence:
            r.get("evidence", {}).pop(eid, None)
    store.mutate_run(run["run_id"], put)
    return {"rid": rid, "eid": eid, "run_id": run["run_id"], "classification": classification, "markdown": md,
            "path": settings.data_dir / "runs" / f"{run['run_id']}.json"}


def stored(seed: dict[str, Any]) -> dict[str, Any]:
    return json.loads(seed["path"].read_text(encoding="utf-8"))


@pytest.fixture()
def forbid_llm_and_execution(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Any LLM, executor or Docker access during re-validation fails the test."""
    calls = {"executor": 0}

    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("re-validation must not call the LLM, the executor or Docker")

    def count_executor() -> Any:
        calls["executor"] += 1
        raise AssertionError("executor invoked")
    monkeypatch.setattr(llm_config, "create_analyzer_model", boom)
    monkeypatch.setattr(analyzer_mod, "generate_rca_detailed", boom)
    monkeypatch.setattr(analyzer_mod, "analyze_experiment", boom)
    monkeypatch.setattr(evidence_mod, "collect_window_logs", boom)
    monkeypatch.setattr(executor_mod, "build_executor_graph", count_executor)
    return calls


# ── 1, 2, 4, 5, 8, 9: a v1.0 false positive becomes passed under v1.1 ─────

def test_previously_failed_report_passes_with_current_validator(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    # The stored report contains the sentence validator v1.0 misread as a RESILIENT claim.
    assert seed["classification"] != "RESILIENT"
    assert "not classified as resilient" in seed["markdown"]
    jobs_before = client.get("/api/jobs").json()
    calls = {}
    monkeypatch.setattr(llm_config, "create_analyzer_model", lambda *a, **k: calls.setdefault("llm", 1))
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: calls.setdefault("executor", 1))

    resp = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["validation_status"] in ("passed", "passed_with_warnings")
    assert body["validation"]["errors"] == []
    assert body["validator_version"] == rca_validation.VALIDATOR_VERSION == "1.1"
    assert body["validation"]["validator_version"] == "1.1" and body["validation"]["revalidated"] is True
    assert body["validation"]["validated_text"] == "raw_llm_output"
    assert body["previous_validation"]["status"] == "failed"
    assert body["previous_validation"]["validator_version"] == "1.0"
    assert [h["validator_version"] for h in body["validation_history"]] == ["1.0"]
    assert body["validation_history"][0]["errors"] == OLD_V1_0_FAILED["errors"]
    assert body["validation_history"][0]["replaced_at"] == body["revalidated_at"]

    assert calls == {}                                                   # no LLM, no executor
    assert client.get("/api/jobs").json() == jobs_before                 # no job started


# ── 3: genuine contradictions still fail ───────────────────────────────────

def test_genuine_contradiction_remains_failed(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, forbid_llm_and_execution: dict,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    wrong = "NON_RESILIENT" if seed["classification"] != "NON_RESILIENT" else "RESILIENT"
    md = seed["markdown"].replace(
        "injected latency into Redis.", f"injected latency into Redis and was classified as {wrong}.")

    def put(r: dict[str, Any]) -> None:
        r["analyses"][seed["eid"]].update(rca_markdown=md, raw_llm_output=md)
    Store(settings).mutate_run(seed["run_id"], put)

    body = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate").json()
    assert body["validation_status"] == "failed"
    assert any(e["check"] == "classification" for e in body["validation"]["errors"])
    assert stored(seed)["analyses"][seed["eid"]]["validation_status"] == "failed"


# ── 6, 7: report integrity ─────────────────────────────────────────────────

VALIDATION_FIELDS = {"validation", "validation_status", "validation_history", "revalidated_at"}


def test_only_validation_metadata_changes(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, forbid_llm_and_execution: dict,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    before = stored(seed)
    reports_before = sorted(p.name for p in settings.reports_dir.glob("*"))

    assert client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate").status_code == 200
    after = stored(seed)

    eid = seed["eid"]
    rec_before, rec_after = before["analyses"][eid], after["analyses"][eid]
    assert {k: v for k, v in rec_after.items() if k not in VALIDATION_FIELDS} == \
           {k: v for k, v in rec_before.items() if k not in VALIDATION_FIELDS}
    assert rec_after["rca_markdown"] == seed["markdown"]               # RCA text identical
    assert rec_after["analyzer"] == GENERATION_META                    # generation metadata identical
    for key in ("results", "evidence", "test_plan", "plan", "experiments"):
        assert after.get(key) == before.get(key)                       # metrics, scores, evidence, config
    result = after["results"][0]
    assert result["metrics"] == before["results"][0]["metrics"]
    assert result["resilience_assessment"] == before["results"][0]["resilience_assessment"]
    assert {k: v for k, v in after.items() if k not in ("analyses", "updated_at")} == \
           {k: v for k, v in before.items() if k not in ("analyses", "updated_at")}
    assert sorted(p.name for p in settings.reports_dir.glob("*")) == reports_before   # no report file written


# ── 13: repeated and concurrent re-validation keep the complete history ───

def test_repeated_revalidation_preserves_complete_history(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, forbid_llm_and_execution: dict,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    url = f"/api/experiments/{seed['rid']}/analysis/revalidate"
    first = client.post(url).json()
    second = client.post(url).json()
    third = client.post(url).json()
    history = third["validation_history"]
    assert len(history) == 3
    assert history[0]["validator_version"] == "1.0" and history[0]["status"] == "failed"
    assert history[1]["validated_at"] == first["validation"]["validated_at"]
    assert history[2]["validated_at"] == second["validation"]["validated_at"]
    assert stored(seed)["analyses"][seed["eid"]]["validation_history"] == history


def test_concurrent_revalidation_does_not_lose_history(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, forbid_llm_and_execution: dict,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    url = f"/api/experiments/{seed['rid']}/analysis/revalidate"
    statuses: list[int] = []
    threads = [threading.Thread(target=lambda: statuses.append(client.post(url).status_code)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert statuses == [200] * 5
    rec = stored(seed)["analyses"][seed["eid"]]
    assert len(rec["validation_history"]) == 5
    assert rec["validation_history"][0]["validator_version"] == "1.0"
    assert all(h.get("validator_version") == "1.1" for h in rec["validation_history"][1:])


def test_report_never_validated_before_is_recorded_in_history(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, forbid_llm_and_execution: dict,
) -> None:
    seed = seed_report(client, settings, monkeypatch, validation=None)
    body = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate").json()
    assert body["previous_validation"] is None
    assert body["validation_history"][0]["status"] is None
    assert "before RCA validation existed" in body["validation_history"][0]["note"]


# ── 10, 11, 12 and other errors: nothing is stored ────────────────────────

def test_missing_experiment_and_missing_report(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert client.post("/api/experiments/run-x:nope/analysis/revalidate").status_code == 404
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    rid = run_one(client)                                               # executed, never analysed
    resp = client.post(f"/api/experiments/{rid}/analysis/revalidate")
    assert resp.status_code == 404 and "No RCA report" in resp.json()["detail"]


def test_failed_analysis_is_not_a_report(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    Store(settings).mutate_run(seed["run_id"], lambda r: r["analyses"][seed["eid"]].update(status="failed"))
    resp = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate")
    assert resp.status_code == 422 and "not a completed RCA report" in resp.json()["detail"]


def test_missing_evidence_is_rejected_and_nothing_changes(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, forbid_llm_and_execution: dict,
) -> None:
    seed = seed_report(client, settings, monkeypatch, keep_evidence=False)
    before = seed["path"].read_bytes()
    resp = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate")
    assert resp.status_code == 422 and "No saved evidence" in resp.json()["detail"]
    assert seed["path"].read_bytes() == before


def test_incomplete_result_is_rejected(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    Store(settings).mutate_run(seed["run_id"], lambda r: r["results"][0].pop("resilience_assessment"))
    resp = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate")
    assert resp.status_code == 422 and "resilience assessment" in resp.json()["detail"]


def test_validation_error_does_not_mark_the_report_passed(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    before = seed["path"].read_bytes()

    def broken(*a: Any, **k: Any) -> Any:
        raise ValueError("validator crashed")
    monkeypatch.setattr(analyzer_mod, "revalidate_report", broken)
    resp = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate")
    assert resp.status_code == 500 and "could not complete" in resp.json()["detail"]
    assert seed["path"].read_bytes() == before
    assert stored(seed)["analyses"][seed["eid"]]["validation_status"] == "failed"


def test_persistence_failure_leaves_stored_validation_unchanged(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    before = seed["path"].read_bytes()

    def disk_full(self: Store, run: dict[str, Any]) -> None:
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(store_mod.Store, "save_run", disk_full)
    resp = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate")
    assert resp.status_code == 500 and "could not be saved" in resp.json()["detail"]
    assert seed["path"].read_bytes() == before


def test_revalidation_is_refused_while_an_analysis_is_running(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    app_client = client
    from stacktester.server import jobs as jobs_mod
    monkeypatch.setattr(jobs_mod.JobManager, "active_analysis", lambda self, rid: {"job_id": "x"})
    resp = app_client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate")
    assert resp.status_code == 409


# ── 14: the dashboard reads exactly what the endpoint returned ────────────

def test_dashboard_views_reflect_the_new_validation(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch, forbid_llm_and_execution: dict,
) -> None:
    seed = seed_report(client, settings, monkeypatch)
    assert client.get("/api/experiments").json()[0]["rca_validation_status"] == "failed"
    body = client.post(f"/api/experiments/{seed['rid']}/analysis/revalidate").json()

    detail = client.get(f"/api/experiments/{seed['rid']}").json()
    assert detail["rca"]["validation"] == body["validation"]
    assert detail["rca"]["validation_status"] == body["validation_status"]
    assert detail["rca"]["validation_history"] == body["validation_history"]
    assert detail["rca"]["revalidated_at"] == body["revalidated_at"]
    assert detail["rca"]["rca_markdown"] == seed["markdown"]
    status = client.get(f"/api/experiments/{seed['rid']}/analysis").json()
    assert status["rca"]["validation_status"] == body["validation_status"]
    assert client.get("/api/experiments").json()[0]["rca_validation_status"] == body["validation_status"]
    assert client.get(f"/api/reports/{seed['rid']}").json()["markdown"] == seed["markdown"]
