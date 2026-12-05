"""Single- and multi-experiment analysis (Resilience Analysis Agent, batch mode).

The LLM is replaced with fakes; the executor graph with tests/test_server.py's
FakeExecutorGraph. No Docker, network or OpenAI access is needed.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from stacktester import consolidated_analysis as cons  # noqa: E402
from stacktester import executor as executor_mod  # noqa: E402
from stacktester import llm_config  # noqa: E402
from stacktester import rca_validation  # noqa: E402
from stacktester.server.app import create_app  # noqa: E402
from stacktester.server.config import Settings  # noqa: E402
from test_server import (  # noqa: E402
    FULL_RCA, FakeExecutorGraph, make_result, run_one, settings, wait_job,  # noqa: F401
)


@pytest.fixture()
def client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


@pytest.fixture(autouse=True)
def analyzer_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """The batch pre-flight check sees a configured Analyzer (the LLM itself is faked)."""
    real = llm_config.settings_view
    monkeypatch.setattr(llm_config, "settings_view",
                        lambda *a, **k: {**real(*a, **k), "valid": True, "api_key_configured": True})


def make_experiments(client: TestClient, monkeypatch: pytest.MonkeyPatch, n: int) -> list[str]:
    """n executed experiments (one run each); record ids in execution order."""
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    ids: list[str] = []
    for _ in range(n):
        before = {r["id"] for r in client.get("/api/experiments").json()}
        run_one(client)
        (new,) = {r["id"] for r in client.get("/api/experiments").json()} - before
        ids.append(new)
    return ids


class AnalysisSpy:
    """Fake analyze_experiment: records order, concurrency and evidence per call."""

    def __init__(self, fail_ids: set[str] | None = None, gate: threading.Event | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_ids = fail_ids or set()
        self.gate = gate
        self.entered = threading.Event()
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        import stacktester.analyzer as analyzer_mod
        eid = kwargs["experiment"].experiment_id
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append(kwargs)
        try:
            for stage in analyzer_mod.ANALYSIS_STAGES:
                kwargs["progress"](stage)
                if stage == "generating_rca":
                    self.entered.set()
                    if self.gate is not None:
                        self.gate.wait(5)
            time.sleep(0.01)
            if eid in self.fail_ids:
                raise analyzer_mod.AnalysisFailed("LLM timed out", {
                    "status": "failed", "rca_markdown": "Analysis failed: LLM timed out",
                    "report_path": None, "error": "LLM timed out"})
            return {"experiment_id": eid, "rca_markdown": FULL_RCA.replace("Text for", f"{eid}:"),
                    "report_path": f"reports/stacktester_report_{eid}.md", "missing_sections": [],
                    "validation_status": "passed", "generated_at": "2026-12-05T10:00:00+00:00",
                    "analyzer": {"provider": "openai", "model": "gpt-test", "prompt_version": "2.1"}}
        finally:
            with self._lock:
                self.active -= 1


def install(monkeypatch: pytest.MonkeyPatch, spy: AnalysisSpy) -> list[list[Any]]:
    import stacktester.analyzer as analyzer_mod
    monkeypatch.setattr(analyzer_mod, "analyze_experiment", spy)
    consolidations: list[list[Any]] = []

    def fake_consolidate(batch_id: str, items: list[Any], **kwargs: Any) -> dict[str, Any]:
        consolidations.append(items)
        for st in cons.CONSOLIDATION_STAGES:
            kwargs["progress"](st)
        md = "\n\n".join(f"## {s}\nConsolidated {s}." for s in cons.CONSOLIDATED_SECTIONS)
        return {"status": "completed", "rca_markdown": md,
                "report_path": f"reports/stacktester_consolidated_{batch_id}.md",
                "generated_at": "2026-12-05T11:00:00+00:00", "missing_sections": [],
                "experiment_ids": [dict(i.result)["experiment_id"] for i in items],
                "analyzer": {"task": "consolidated", "prompt_version": cons.CONSOLIDATED_PROMPT_VERSION},
                "validation_status": "passed", "validation": {"status": "passed"}}
    monkeypatch.setattr(cons, "consolidate", fake_consolidate)
    return consolidations


def wait_batch(client: TestClient, batch_id: str, timeout: float = 8.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        resp = client.get(f"/api/analysis-batches/{batch_id}")
        assert resp.status_code == 200, resp.text
        b = resp.json()
        if b["status"] not in ("queued", "running"):
            return b
        time.sleep(0.02)
    raise AssertionError(f"batch {batch_id} did not finish")


def runs_by_eid(settings: Settings) -> dict[str, dict[str, Any]]:
    out = {}
    for f in (settings.data_dir / "runs").glob("run-*.json"):
        run = json.loads(f.read_text(encoding="utf-8"))
        for r in run.get("results") or []:
            out[r["experiment_id"]] = run
    return out


# ── 1. single mode unchanged ────────────────────────────────

def test_single_analysis_still_works_and_lists_eligibility(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (rid,) = make_experiments(client, monkeypatch, 1)
    row = client.get("/api/experiments").json()[0]
    assert row["analysis_eligible"] is True and row["analysis_ineligible_reason"] is None
    spy = AnalysisSpy()
    install(monkeypatch, spy)
    job = client.post(f"/api/experiments/{rid}/analyze").json()
    assert wait_job(client, job["job_id"])["status"] == "completed"
    status = client.get(f"/api/experiments/{rid}/analysis").json()
    assert status["analysis_status"] == "completed" and len(spy.calls) == 1


# ── 3, 4. selection limits ──────────────────────────────────

@pytest.mark.parametrize("body", [
    {"record_ids": []},
    {"record_ids": ["a", "b", "c", "d", "e", "f"]},
    {"record_ids": ["a", "a"]},
    {"record_ids": ["a"], "regenerate_ids": ["b"]},
])
def test_batch_selection_is_validated(client: TestClient, body: dict[str, Any]) -> None:
    assert client.post("/api/analysis-batches", json=body).status_code == 422


def test_batch_rejects_unknown_experiments(client: TestClient) -> None:
    assert client.post("/api/analysis-batches", json={"record_ids": ["nope"]}).status_code == 404


def test_ineligible_experiments_cannot_be_selected(client: TestClient, settings: Settings) -> None:
    (settings.project_root / "execution_report.json").write_text(json.dumps(
        {"plan_summary": "x", "total_experiments": 1, "results": [make_result("cli-exp")],
         "overall_status": "ok"}, default=str), encoding="utf-8")
    row = client.get("/api/experiments").json()[0]
    assert row["source"] == "legacy" and row["analysis_eligible"] is False
    assert "configuration" in row["analysis_ineligible_reason"]
    resp = client.post("/api/analysis-batches", json={"record_ids": [row["id"]]})
    assert resp.status_code == 422 and "cli-exp" in resp.json()["detail"]
    assert client.get("/api/analysis-batches").json() == []


# ── 5, 6, 7, 8, 9, 16. sequential, isolated, persisted separately ──

def test_batch_runs_sequentially_with_separate_evidence_then_consolidates(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rids = make_experiments(client, monkeypatch, 3)
    spy = AnalysisSpy()
    consolidations = install(monkeypatch, spy)

    resp = client.post("/api/analysis-batches", json={"record_ids": rids})
    assert resp.status_code == 200
    batch = wait_batch(client, resp.json()["batch_id"])

    assert batch["status"] == "completed"
    assert spy.max_active == 1                                         # never concurrent
    called = [c["experiment"].experiment_id for c in spy.calls]
    assert called == [i["experiment_id"] for i in batch["experiments"]]  # in selection order
    assert [i["record_id"] for i in batch["experiments"]] == rids

    runs = runs_by_eid(settings)
    for call in spy.calls:                                             # each from its own evidence
        eid = call["experiment"].experiment_id
        assert call["saved_logs"] == runs[eid]["evidence"][eid]
        assert call["result"]["experiment_id"] == eid
    for eid, run in runs.items():                                      # each RCA saved with its run
        assert run["analyses"][eid]["status"] == "completed"
        assert f"{eid}:" in run["analyses"][eid]["rca_markdown"]
        assert run["analyses"][eid]["analyzer"]["prompt_version"] == "2.1"
        assert run["analyses"][eid]["validation_status"] == "passed"

    assert len(consolidations) == 1 and len(consolidations[0]) == 3
    assert batch["progress"] == {"total": 3, "completed": 3, "failed": 0, "running": 0, "pending": 0}
    assert all(i["status"] == "completed" and i["report_path"] for i in batch["experiments"])
    c = batch["consolidated"]
    assert c["status"] == "completed" and c["report_id"] == f"consolidated:{batch['batch_id']}"
    assert c["analyzer"]["task"] == "consolidated"

    # The consolidated report is its own report; individual reports are unchanged.
    reports = client.get("/api/reports").json()
    kinds = {r["report_id"]: r["kind"] for r in reports}
    assert kinds[c["report_id"]] == "consolidated"
    assert sum(k == "run" for k in kinds.values()) == 3
    dl = client.get(f"/api/reports/{c['report_id']}/download")
    assert dl.status_code == 200 and "14. Evidence Limitations" in dl.text
    assert f"stacktester_consolidated_{batch['batch_id']}.md" in dl.headers["content-disposition"]
    for rid in rids:
        assert client.get(f"/api/experiments/{rid}/analysis").json()["analysis_status"] == "completed"
    # Persisted under data/batches/<id>.json
    stored = json.loads((settings.batches_dir / f"{batch['batch_id']}.json").read_text(encoding="utf-8"))
    assert stored["status"] == "completed" and stored["consolidated"]["status"] == "completed"


# ── 10, 11. failure handling and retry ──────────────────────

def test_failed_experiment_blocks_consolidation_and_retry_skips_successes(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rids = make_experiments(client, monkeypatch, 3)
    eids = [client.get(f"/api/experiments/{r}").json()["summary"]["experiment_id"] for r in rids]
    spy = AnalysisSpy(fail_ids={eids[1]})
    consolidations = install(monkeypatch, spy)

    batch = wait_batch(client, client.post("/api/analysis-batches", json={"record_ids": rids}).json()["batch_id"])
    assert batch["status"] == "partially_failed" and batch["can_retry"] is True
    assert [i["status"] for i in batch["experiments"]] == ["completed", "failed", "completed"]
    assert "LLM timed out" in batch["experiments"][1]["error"]
    assert eids[1] in batch["error"]
    assert consolidations == []                                        # not consolidated
    assert batch["consolidated"]["status"] == "not_started"
    assert len(spy.calls) == 3                                         # continued past the failure

    spy.fail_ids.clear()
    spy.calls.clear()
    retry = client.post(f"/api/analysis-batches/{batch['batch_id']}/retry")
    assert retry.status_code == 200
    batch = wait_batch(client, batch["batch_id"])
    assert batch["status"] == "completed" and batch["attempts"] == 2
    assert [c["experiment"].experiment_id for c in spy.calls] == [eids[1]]   # only the failed one
    assert len(consolidations) == 1
    assert client.post(f"/api/analysis-batches/{batch['batch_id']}/retry").status_code == 409


def test_failed_regeneration_keeps_the_existing_report(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (rid,) = make_experiments(client, monkeypatch, 1)
    eid = client.get(f"/api/experiments/{rid}").json()["summary"]["experiment_id"]
    install(monkeypatch, AnalysisSpy())
    wait_job(client, client.post(f"/api/experiments/{rid}/analyze").json()["job_id"])
    before = runs_by_eid(settings)[eid]["analyses"][eid]

    install(monkeypatch, AnalysisSpy(fail_ids={eid}))
    batch = wait_batch(client, client.post("/api/analysis-batches", json={
        "record_ids": [rid], "regenerate_ids": [rid]}).json()["batch_id"])
    assert batch["experiments"][0]["status"] == "failed"
    run = runs_by_eid(settings)[eid]
    assert run["analyses"][eid] == before                              # still accessible
    assert run["analysis_history"][eid][-1]["status"] == "failed"


# ── 12. existing RCAs: reuse by default, regenerate only on request ──

def test_existing_reports_are_reused_unless_regeneration_is_requested(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rids = make_experiments(client, monkeypatch, 2)
    eids = [client.get(f"/api/experiments/{r}").json()["summary"]["experiment_id"] for r in rids]
    spy = AnalysisSpy()
    consolidations = install(monkeypatch, spy)
    wait_job(client, client.post(f"/api/experiments/{rids[0]}/analyze").json()["job_id"])
    first = runs_by_eid(settings)[eids[0]]["analyses"][eids[0]]
    spy.calls.clear()

    batch = wait_batch(client, client.post("/api/analysis-batches", json={"record_ids": rids}).json()["batch_id"])
    assert [i["mode"] for i in batch["experiments"]] == ["reuse", "analyse"]
    assert batch["experiments"][0]["status"] == "reused"
    assert [c["experiment"].experiment_id for c in spy.calls] == [eids[1]]
    assert runs_by_eid(settings)[eids[0]]["analyses"][eids[0]] == first   # untouched
    assert batch["status"] == "completed" and len(consolidations) == 1

    spy.calls.clear()
    batch = wait_batch(client, client.post("/api/analysis-batches", json={
        "record_ids": rids, "regenerate_ids": [rids[0]]}).json()["batch_id"])
    assert [i["mode"] for i in batch["experiments"]] == ["regenerate", "reuse"]
    assert [c["experiment"].experiment_id for c in spy.calls] == [eids[0]]
    run = runs_by_eid(settings)[eids[0]]
    assert run["analysis_history"][eids[0]][0] == first                 # old report kept
    assert len(consolidations) == 2


# ── 13, 14. duplicates and live progress ────────────────────

def test_duplicate_jobs_are_prevented_and_progress_reflects_backend_state(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rids = make_experiments(client, monkeypatch, 2)
    gate = threading.Event()
    spy = AnalysisSpy(gate=gate)
    install(monkeypatch, spy)

    first = client.post("/api/analysis-batches", json={"record_ids": rids})
    assert first.status_code == 200
    batch_id = first.json()["batch_id"]
    assert spy.entered.wait(5)

    live = client.get(f"/api/analysis-batches/{batch_id}").json()
    assert live["status"] == "running" and live["current_index"] == 0
    assert live["current_record_id"] == rids[0] and live["stage"] == "generating_rca"
    assert "Analysing experiment 1 of 2" in live["message"]
    assert [i["status"] for i in live["experiments"]] == ["running", "pending"]
    assert live["progress"]["completed"] == 0 and live["job"]["kind"] == "batch"

    # Another batch, or a single analysis of a claimed experiment, is refused.
    assert client.post("/api/analysis-batches", json={"record_ids": [rids[1]]}).status_code == 409
    assert client.post(f"/api/experiments/{rids[0]}/analyze").status_code == 409
    assert client.post(f"/api/experiments/{rids[1]}/analyze").status_code == 409
    waiting = client.get(f"/api/experiments/{rids[1]}/analysis").json()
    assert waiting["can_analyze"] is False and "Waiting for its turn" in waiting["analyze_unavailable_reason"]
    assert client.get(f"/api/experiments/{rids[0]}/analysis").json()["analysis_status"] == "running"
    assert len(client.get("/api/analysis-batches").json()) == 1       # the rejected batch was discarded

    gate.set()
    done = wait_batch(client, batch_id)
    assert done["status"] == "completed" and done["progress"]["completed"] == 2
    assert done["job"] is None and done["current_record_id"] is None
    assert len(spy.calls) == 2


def test_single_analysis_blocks_a_batch_containing_that_experiment(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rids = make_experiments(client, monkeypatch, 2)
    gate = threading.Event()
    spy = AnalysisSpy(gate=gate)
    install(monkeypatch, spy)
    job = client.post(f"/api/experiments/{rids[0]}/analyze").json()
    assert spy.entered.wait(5)
    resp = client.post("/api/analysis-batches", json={"record_ids": rids})
    assert resp.status_code == 409 and rids[0] in resp.json()["detail"]
    gate.set()
    wait_job(client, job["job_id"])
    assert client.get("/api/analysis-batches").json() == []


# ── 15. refresh / restart ───────────────────────────────────

def test_batch_progress_survives_refresh_and_server_restart(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rids = make_experiments(client, monkeypatch, 2)
    gate = threading.Event()
    spy = AnalysisSpy(gate=gate)
    install(monkeypatch, spy)
    batch_id = client.post("/api/analysis-batches", json={"record_ids": rids}).json()["batch_id"]
    assert spy.entered.wait(5)

    # A browser refresh only re-reads the persisted batch.
    listed = client.get("/api/analysis-batches").json()
    assert listed[0]["batch_id"] == batch_id and listed[0]["status"] == "running"
    assert "rca_markdown" not in (listed[0]["consolidated"] or {})

    # A new server process marks it interrupted and keeps what it knows.
    restarted = TestClient(create_app(settings))
    b = restarted.get(f"/api/analysis-batches/{batch_id}").json()
    assert b["status"] == "interrupted" and b["can_retry"] is True
    assert b["experiments"][0]["status"] == "failed" and b["experiments"][1]["status"] == "pending"
    gate.set()


# ── consolidated report generation and validation (unit) ────

class FakeResponse:
    def __init__(self, content: str) -> None:
        self.content = content
        self.response_metadata = {"id": "resp-1", "model_name": "gpt-test"}
        self.usage_metadata = {"input_tokens": 10, "output_tokens": 20, "total_tokens": 30}


class FakeModel:
    model_name = "gpt-test"
    temperature = 0.2

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.messages: list[Any] = []

    def invoke(self, messages: list[Any]) -> FakeResponse:
        self.messages = messages
        return FakeResponse(self.reply)


def _inputs(n: int = 2) -> list[cons.ExperimentInput]:
    out = []
    for i in range(n):
        result = make_result(f"redis-latency-{i}")
        out.append(cons.ExperimentInput(
            record_id=f"run-{i}:redis-latency-{i}", report_id=f"run-{i}:redis-latency-{i}",
            configuration={"experiment_id": f"redis-latency-{i}", "latency_ms": 300, "duration_seconds": 5},
            result=result,
            analysis={"status": "completed", "rca_markdown": FULL_RCA + "\nRAW LOG LINE xyz",
                      "report_path": f"reports/stacktester_report_redis-latency-{i}.md",
                      "generated_at": "2026-12-05T10:00:00+00:00", "validation_status": "passed",
                      "evidence_summary": {"limitations": [f"limitation {i}"]}}))
    return out


def test_consolidate_uses_summaries_enforces_tables_and_saves_separately(tmp_path: Any) -> None:
    items = _inputs()
    ra = [dict(i.result)["resilience_assessment"] for i in items]
    reply = "\n\n".join(
        f"## {s}\n[Observed] redis-latency-0 and redis-latency-1 were tested." for s in cons.CONSOLIDATED_SECTIONS)
    model = FakeModel(reply)
    record = cons.consolidate("batch-abc", items, model=model, reports_dir=tmp_path)

    prompt = model.messages[1].content
    assert "redis-latency-0" in prompt and "redis-latency-1" in prompt
    assert "limitation 1" in prompt
    assert "stdout" not in prompt and '"observations"' not in prompt      # no raw probe data / logs
    md = record["rca_markdown"]
    assert record["status"] == "completed" and record["missing_sections"] == []
    assert "| 1 | `redis-latency-0` |" in md                              # deterministic tables
    assert "no combined score is calculated" in md
    assert f"{ra[0]['overall_score']}" in md
    assert "stacktester_report_redis-latency-1.md" in md
    meta = record["analyzer"]
    assert meta["task"] == "consolidated" and meta["prompt_version"] == cons.CONSOLIDATED_PROMPT_VERSION
    assert meta["model"] == "gpt-test" and record["validation_status"] in ("passed", "passed_with_warnings")
    path = tmp_path / "stacktester_consolidated_batch-abc.md"
    assert record["report_path"] == str(path) and path.is_file()

    again = cons.consolidate("batch-abc", items, model=FakeModel(reply), reports_dir=tmp_path)
    assert again["report_path"] != record["report_path"]                # never overwritten
    assert path.read_text(encoding="utf-8").count("# StackTester Consolidated") == 1


def test_consolidate_failure_is_reported_without_saving(tmp_path: Any) -> None:
    class Boom:
        model_name = "gpt-test"

        def invoke(self, messages: list[Any]) -> Any:
            raise TimeoutError("timed out")

    from stacktester.analyzer import AnalysisFailed
    with pytest.raises(AnalysisFailed) as exc:
        cons.consolidate("batch-x", _inputs(1), model=Boom(), reports_dir=tmp_path)
    assert exc.value.record["status"] == "failed" and exc.value.record["report_path"] is None
    assert list(tmp_path.iterdir()) == []


def test_consolidated_validation_flags_invented_scores_and_claims() -> None:
    exps = [{"experiment_id": "a-1", "overall_score": 82.5, "classification": "RESILIENT"},
            {"experiment_id": "b-2", "overall_score": 40.0, "classification": "NON_RESILIENT"}]
    md = "\n\n".join(f"## {s}\nok" for s in cons.CONSOLIDATED_SECTIONS)
    good = "a-1 scored 82.5/100 and was RESILIENT. b-2 scored 40/100. They may share a common root cause."
    assert rca_validation.validate_consolidated(good, md, exps, cons.CONSOLIDATED_SECTIONS)["status"] == "passed"

    bad = ("a-1 was NON_RESILIENT. The overall resilience score is 61. One run scored 77/100. "
           "The common root cause is Redis.")
    v = rca_validation.validate_consolidated(bad, "## 1. Executive Summary\n", exps, cons.CONSOLIDATED_SECTIONS)
    checks = {c["name"]: c["status"] for c in v["checks"]}
    assert v["status"] == "failed"
    assert checks["classification"] == "failed" and checks["scores"] == "failed"
    assert checks["aggregate_score"] == "failed" and checks["required_sections"] == "failed"
    assert checks["common_root_cause"] == "warning" and checks["experiment_coverage"] == "warning"
