"""Tests for the dashboard control-plane API (stacktester/server).

The LLM planner and the executor graph are replaced with fakes, so these tests
exercise only the HTTP layer, validation, background jobs and persistence. No
network, Docker or OpenAI access is needed.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from stacktester import executor as executor_mod  # noqa: E402
from stacktester import planner as planner_mod  # noqa: E402
from stacktester.executor import ExperimentResult, ServiceStatus  # noqa: E402
from stacktester.metrics import calculate_experiment_metrics  # noqa: E402
from stacktester.resilience import assess_resilience  # noqa: E402
from stacktester.server import health as health_mod  # noqa: E402
from stacktester.server.app import create_app  # noqa: E402
from stacktester.server.config import Settings  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
FULL_RCA = "\n\n".join(f"## {s}\nText for {s}." for s in [
    "1. Executive Summary", "2. Experiment Configuration", "3. Performance Comparison",
    "4. Performance Impact", "5. Recovery Analysis", "6. Evidence from Logs and Health Checks",
    "7. Root Cause Analysis", "8. Affected Components", "9. Recommendations",
    "10. Severity and Confidence", "11. Resilience Assessment",
])


# ── fixtures ────────────────────────────────────────────────

@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    (tmp_path / "reports").mkdir()
    (tmp_path / "docker-compose.yml").write_text(
        (REPO / "docker-compose.yml").read_text(encoding="utf-8"), encoding="utf-8")
    return Settings(
        project_root=tmp_path, data_dir=tmp_path / "data", reports_dir=tmp_path / "reports",
        compose_file=tmp_path / "docker-compose.yml",
        api_base_url="http://127.0.0.1:9", healthcheck_url="http://127.0.0.1:9/health",
        proxy_api_map={"redis": "http://127.0.0.1:9", "postgres": "http://127.0.0.1:9"},
        cors_origins=["http://localhost:5173"],
    )


@pytest.fixture()
def client(settings: Settings) -> TestClient:
    return TestClient(create_app(settings))


def _probe_cycle(ms: float, ok: bool = True) -> dict[str, Any]:
    obs = {"method": "GET", "target_service": "redis", "endpoint": "/kv/k", "key": "k",
           "success": ok, "status_code": 200 if ok else 503, "response_time_ms": ms,
           "app_latency_ms": None, "value_matches": True if ok else None,
           "error_type": None if ok else "http_error", "error": None,
           "timestamp": "2026-12-03T10:00:00+00:00"}
    return {"target_service": "redis", "key": "k", "success": ok, "observations": [obs, dict(obs)]}


def make_result(experiment_id: str) -> dict[str, Any]:
    obs = {"baseline": [_probe_cycle(10)] * 3, "during_fault": [_probe_cycle(40)] * 3,
           "recovery": [_probe_cycle(11)] * 3}
    result = ExperimentResult(
        experiment_id=experiment_id, target_service="redis", fault_type="latency",
        status=ServiceStatus.HEALTHY,
        health_response={"status": "healthy", "checks": {"redis": "ok", "postgres": "ok"}},
        observations=obs,
        metrics=calculate_experiment_metrics(obs, inject_ok=True,
                                             cleanup_completed_at="2026-12-03T10:00:00+00:00"),
        cleanup_completed_at="2026-12-03T10:00:00+00:00",
        started_at="2026-12-03T10:00:00+00:00", finished_at="2026-12-03T10:00:20+00:00",
    )
    result.resilience_assessment = assess_resilience(result.model_dump(mode="json"))
    return result.model_dump()


class FakeExecutorGraph:
    """Mimics build_executor_graph().stream(..., stream_mode='updates')."""

    def __init__(self, gate: threading.Event | None = None,
                 after_result: threading.Event | None = None) -> None:
        self.gate = gate
        self.after_result = after_result   # pause after the result exists, before evidence/cleanup
        self.states: list[dict[str, Any]] = []

    def stream(self, state: dict[str, Any], config: dict[str, Any] | None = None,
               stream_mode: str = "updates"):
        self.states.append(state)
        exp_id = state["plan"]["execution_order"][0]
        yield {"load_plan": {"experiments": state["plan"]["experiments"], "current_index": 0}}
        executor_mod.logger.info("━━━ [1/1] %s ━━━ target=redis fault=latency", exp_id)
        if self.gate is not None:
            self.gate.wait(5)
        result = make_result(exp_id)
        yield {"execute_experiment": {"results": [result]}}
        if self.after_result is not None:
            self.after_result.wait(5)
        # The real executor saves the experiment-window logs; it never runs the analyzer.
        yield {"collect_evidence": {"evidence": [{"experiment_id": exp_id, "logs": saved_logs(result)}],
                                    "current_index": 1}}
        yield {"summarize": {"report": {"plan_summary": "s", "total_experiments": 1,
                                        "results": [result], "overall_status": "RESILIENT — ok"}}}


def saved_logs(result: dict[str, Any]) -> dict[str, Any]:
    from stacktester import evidence

    window = evidence.experiment_window(result)
    logs = evidence.log_evidence_from_text(
        {"api": "2026-12-03T10:00:05.000Z ERROR redis timeout after 300ms\n"
                "2026-12-03T10:00:15.000Z INFO redis reconnected"}, window=window)
    return evidence.log_evidence_to_dict(logs)


def fake_analysis(monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]] | None = None,
                  markdown: str | None = None) -> None:
    """Replace the LLM pipeline with a stub that records how it was called."""
    import stacktester.analyzer as analyzer_mod

    def fake(**kwargs: Any) -> dict[str, Any]:
        if calls is not None:
            calls.append(kwargs)
        for stage in analyzer_mod.ANALYSIS_STAGES:
            (kwargs.get("progress") or (lambda s: None))(stage)
        return {"experiment_id": kwargs["experiment"].experiment_id, "rca_markdown": markdown or FULL_RCA,
                "report_path": "reports/stacktester_report_x.md", "missing_sections": []}
    monkeypatch.setattr(analyzer_mod, "analyze_experiment", fake)


def run_one(client: TestClient) -> str:
    """Execute one experiment through the API and return its record id."""
    wait_job(client, client.post("/api/experiments", json=LATENCY_BODY).json()["job_id"])
    return client.get("/api/experiments").json()[0]["id"]


def wait_job(client: TestClient, job_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("completed", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


LATENCY_BODY = {"name": "Redis latency", "target_service": "redis", "fault_type": "latency",
                "duration_seconds": 5, "latency_ms": 300, "jitter_ms": 50}


# ── meta / catalog ──────────────────────────────────────────

def test_health_and_catalog_reflect_backend_models(client: TestClient) -> None:
    assert client.get("/api/health").json()["status"] == "ok"
    cat = client.get("/api/catalog").json()
    assert {f["name"] for f in cat["fault_types"]} == {"latency", "partition", "bandwidth", "timeout", "slicer"}
    assert {t["name"] for t in cat["targets"]} == {"redis", "postgres"}
    assert len(cat["rca_sections"]) == 11


def test_settings_never_expose_api_key(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret")
    body = client.get("/api/settings").text
    assert "sk-test-secret" not in body
    assert json.loads(body)["openai_api_key_configured"] is True


def test_cors_allows_vite_dev_origin(client: TestClient) -> None:
    r = client.options("/api/health", headers={"Origin": "http://localhost:5173",
                                               "Access-Control-Request-Method": "GET"})
    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"


# ── compose validation & planner ────────────────────────────

@pytest.mark.parametrize("yaml_text,status", [
    ("services: [", 422),
    ("- a\n- b\n", 422),
    ("version: '3'\n", 422),
    ("services:\n  api: 5\n", 422),
])
def test_invalid_compose_rejected(client: TestClient, yaml_text: str, status: int) -> None:
    assert client.post("/api/planner/parse", json={"compose_yaml": yaml_text}).status_code == status


def test_oversized_and_alias_heavy_compose_rejected(client: TestClient) -> None:
    big = "services:\n  a: {}\n" + "#" * (300 * 1024)
    assert client.post("/api/planner/parse", json={"compose_yaml": big}).status_code == 413
    aliases = "x: &x 1\nservices:\n  a:\n    environment:\n" + "".join(
        f"      K{i}: *x\n" for i in range(250))
    assert client.post("/api/planner/parse", json={"compose_yaml": aliases}).status_code == 422


def test_parse_uses_planner_parser(client: TestClient) -> None:
    raw = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    data = client.post("/api/planner/parse", json={"compose_yaml": raw}).json()
    assert set(data["services"]) == {"redis", "postgres", "toxiproxy-redis", "toxiproxy-db", "api"}
    assert data["dependency_graph"]["adjacency"]["api"] == ["toxiproxy-redis", "toxiproxy-db"]


def test_planner_job_generates_plan_then_approve_and_execute(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = json.loads((REPO / "examples" / "redis-latency-plan.json").read_text(encoding="utf-8"))

    class FakePlannerGraph:
        def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
            assert "services:" in state["compose_raw"]
            return {"test_plan": plan}

    monkeypatch.setattr(planner_mod, "build_planner_graph", lambda: FakePlannerGraph())
    fake_exec = FakeExecutorGraph()
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: fake_exec)

    raw = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    r = client.post("/api/planner/analyze", json={"compose_yaml": raw, "filename": "dc.yml"}).json()
    assert "api" in r["plan"]["services"]
    job = wait_job(client, r["job"]["job_id"])
    assert job["status"] == "completed"
    plan_id = r["plan"]["plan_id"]
    stored = client.get(f"/api/plans/{plan_id}").json()
    assert stored["status"] == "draft" and stored["test_plan"]["experiments"][0]["latency_ms"] == 300

    assert client.post(f"/api/plans/{plan_id}/execute").status_code == 409  # not approved yet
    assert client.post(f"/api/plans/{plan_id}/approve").json()["status"] == "approved"
    exec_job = client.post(f"/api/plans/{plan_id}/execute").json()
    assert wait_job(client, exec_job["job_id"])["status"] == "completed"
    assert fake_exec.states[0]["plan"]["execution_order"] == ["stacktester-redis-latency-01"]
    assert fake_exec.states[0]["healthcheck_url"] == "http://127.0.0.1:9/health"


def test_planner_failure_is_recorded(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    class Boom:
        def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("OPENAI_API_KEY missing")

    monkeypatch.setattr(planner_mod, "build_planner_graph", lambda: Boom())
    raw = "services:\n  api:\n    build: .\n"
    r = client.post("/api/planner/analyze", json={"compose_yaml": raw}).json()
    assert wait_job(client, r["job"]["job_id"])["status"] == "failed"
    plan = client.get(f"/api/plans/{r['plan']['plan_id']}").json()
    assert plan["status"] == "failed" and "OPENAI_API_KEY" in plan["error"]
    assert client.post(f"/api/plans/{plan['plan_id']}/approve").status_code == 409


def test_approve_rejects_plan_with_unmapped_target(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = json.loads((REPO / "examples" / "redis-latency-plan.json").read_text(encoding="utf-8"))
    plan["experiments"][0]["target_service"] = "kafka"

    class G:
        def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
            return {"test_plan": plan}

    monkeypatch.setattr(planner_mod, "build_planner_graph", lambda: G())
    r = client.post("/api/planner/analyze", json={"compose_yaml": "services:\n  a: {}\n"}).json()
    wait_job(client, r["job"]["job_id"])
    resp = client.post(f"/api/plans/{r['plan']['plan_id']}/approve")
    assert resp.status_code == 422 and "kafka" in resp.json()["detail"]


# ── manual experiments ──────────────────────────────────────

@pytest.mark.parametrize("change,fragment", [
    ({"latency_ms": None}, "latency_ms"),
    ({"target_service": "mysql"}, "Unsupported target"),
    ({"duration_seconds": 0}, "duration_seconds"),
    ({"duration_seconds": 601}, "at most"),
    ({"fault_type": "not-a-fault"}, "fault_type"),
    ({"name": "../etc"}, "name"),
])
def test_experiment_validation(client: TestClient, change: dict[str, Any], fragment: str) -> None:
    body = {**LATENCY_BODY, **change}
    r = client.post("/api/experiments", json=body)
    assert r.status_code == 422
    assert fragment in json.dumps(r.json())


def test_manual_experiment_runs_existing_executor_and_persists(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeExecutorGraph()
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: fake)
    body = {**LATENCY_BODY, "rate_kb": 99}  # irrelevant parameter must be dropped
    job = client.post("/api/experiments", json=body).json()
    done = wait_job(client, job["job_id"])
    assert done["status"] == "completed" and done["progress"] == 1.0
    assert any("━━━ [1/1]" in line for line in done["logs"])

    exp = fake.states[0]["plan"]["experiments"][0]
    assert exp["fault_type"] == "latency" and exp["latency_ms"] == 300 and exp["rate_kb"] is None
    assert exp["experiment_id"].startswith("redis-latency-")

    rows = client.get("/api/experiments").json()
    row = next(r for r in rows if r["source"] == "dashboard")
    assert row["duration_seconds"] == 5
    # Execution never starts the Resilience Analysis Agent: awaiting an explicit request.
    assert row["rca_status"] == "missing" and row["analysis_status"] == "not_started"
    assert row["evidence_saved"] is True

    detail = client.get(f"/api/experiments/{row['id']}").json()
    stored_score = detail["result"]["resilience_assessment"]["overall_score"]
    assert detail["summary"]["overall_score"] == stored_score  # passed through, not recomputed
    assert detail["can_analyze"] is True and detail["rca"] is None

    # Persisted to disk: a fresh app instance sees the same run.
    fresh = TestClient(create_app(settings))
    assert any(r["id"] == row["id"] for r in fresh.get("/api/experiments").json())
    assert list((settings.data_dir / "runs").glob("run-*.json"))


def test_only_one_execution_at_a_time(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = threading.Event()
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph(gate))
    first = client.post("/api/experiments", json=LATENCY_BODY).json()
    second = client.post("/api/experiments", json=LATENCY_BODY)
    assert second.status_code == 409
    gate.set()
    assert wait_job(client, first["job_id"])["status"] == "completed"


def test_failed_analysis_can_be_retried_with_analyzer(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_exec = FakeExecutorGraph()
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: fake_exec)
    rid = run_one(client)
    # First attempt fails (no OPENAI_API_KEY in tests): recorded, retry allowed.
    failed = wait_job(client, client.post(f"/api/experiments/{rid}/analyze").json()["job_id"])
    assert failed["status"] == "failed"
    detail = client.get(f"/api/experiments/{rid}").json()
    assert detail["rca"]["status"] == "failed" and detail["can_analyze"] is True
    assert detail["analysis_status"] == "failed"

    calls: list[dict[str, Any]] = []
    fake_analysis(monkeypatch, calls)
    job = client.post(f"/api/experiments/{rid}/analyze").json()
    assert wait_job(client, job["job_id"])["status"] == "completed"
    assert calls[0]["reports_dir"] == settings.reports_dir
    assert calls[0]["result"]["resilience_assessment"] is not None
    detail = client.get(f"/api/experiments/{rid}").json()
    assert detail["rca"]["status"] == "completed" and detail["analysis_status"] == "completed"
    assert client.post(f"/api/experiments/{rid}/analyze").status_code == 409
    assert len(fake_exec.states) == 1          # the experiment itself was never re-run


# ── reports & legacy data ───────────────────────────────────

def test_legacy_report_and_rca_files_are_exposed_read_only(client: TestClient, settings: Settings) -> None:
    result = make_result("cli-exp")
    (settings.project_root / "execution_report.json").write_text(json.dumps(
        {"plan_summary": "x", "total_experiments": 1, "results": [result], "overall_status": "ok"},
        default=str), encoding="utf-8")
    (settings.reports_dir / "stacktester_report_cli-exp.md").write_text(
        "# StackTester Report: cli-exp\n_Generated: 2026-12-03T10:00:00+00:00_\n\n" + FULL_RCA,
        encoding="utf-8")

    rows = client.get("/api/experiments").json()
    assert rows[0]["source"] == "legacy" and rows[0]["rca_status"] == "completed"
    detail = client.get(f"/api/experiments/{rows[0]['id']}").json()
    assert detail["can_analyze"] is False and detail["configuration"] is None

    reports = client.get("/api/reports").json()
    assert reports[0]["report_id"] == "file:stacktester_report_cli-exp.md"
    assert reports[0]["experiment_record_id"] == rows[0]["id"]
    full = client.get("/api/reports/file:stacktester_report_cli-exp.md").json()
    assert len(full["present_sections"]) == 11 and full["missing_sections"] == []
    dl = client.get("/api/reports/file:stacktester_report_cli-exp.md/download")
    assert dl.status_code == 200 and "attachment" in dl.headers["content-disposition"]


@pytest.mark.parametrize("report_id", [
    "file:..%2Fdocker-compose.yml", "file:..\\docker-compose.yml", "nope", "a__b",
])
def test_report_lookup_cannot_escape_reports_dir(client: TestClient, report_id: str) -> None:
    assert client.get(f"/api/reports/{report_id}").status_code == 404


def test_summary_aggregates_stored_scores(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    rid = run_one(client)
    fake_analysis(monkeypatch)
    wait_job(client, client.post(f"/api/experiments/{rid}/analyze").json()["job_id"])
    s = client.get("/api/dashboard/summary").json()
    row = client.get("/api/experiments").json()[0]
    assert s["total_experiments"] == 1
    assert s["average_score"] == row["overall_score"]
    assert s["trend"][0]["score"] == row["overall_score"]
    assert s["latest_findings"][0]["executive_summary"].startswith("Text for 1.")
    assert {a["agent"] for a in s["activity"]} >= {"executor", "analyzer"}


def test_interrupted_runs_are_marked_on_startup(settings: Settings) -> None:
    runs = settings.data_dir / "runs"
    runs.mkdir(parents=True)
    (runs / "run-x.json").write_text(json.dumps({
        "run_id": "run-x", "source": "dashboard", "status": "running", "created_at": "t",
        "results": [], "plan": None}), encoding="utf-8")
    client = TestClient(create_app(settings))
    run = client.get("/api/runs/run-x").json()
    assert run["status"] == "interrupted" and "Toxiproxy" in run["error"]


# ── infrastructure health ───────────────────────────────────

def test_health_keeps_container_and_application_signals_separate(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(health_mod, "docker_status",
                        lambda s: {"available": False, "reason": "Docker CLI not found on PATH.", "services": {}})
    snap = client.get("/api/dashboard/health").json()
    assert snap["overall"] == "unreachable"
    by_id = {c["id"]: c for c in snap["components"]}
    assert set(by_id) == {"api", "redis", "postgres", "toxiproxy-redis", "toxiproxy-db"}
    for c in by_id.values():
        assert c["container"]["state"] == "unknown"  # never inferred from HTTP checks
    assert by_id["api"]["application"]["status"] == "unreachable"
    assert by_id["redis"]["application"]["status"] == "unknown"


def test_parse_compose_ps_formats() -> None:
    ndjson = ('{"Service":"api","Name":"st-api-1","State":"running","Health":"healthy",'
              '"Status":"Up","Publishers":[{"PublishedPort":8081,"TargetPort":8000,"Protocol":"tcp"}]}\n'
              '{"Service":"redis","State":"exited","Health":"","Status":"Exited (0)"}')
    rows = health_mod._parse_compose_ps(ndjson)
    assert [r["Service"] for r in rows] == ["api", "redis"]
    assert health_mod._parse_compose_ps('[{"Service":"api"}]')[0]["Service"] == "api"
    assert health_mod._parse_compose_ps("") == []


# ── Experiment reliability settings & lifecycle ──────────────

def test_executor_receives_reliability_settings(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses
    custom = dataclasses.replace(settings, cooldown_seconds=5.0, recovery_window_seconds=40.0,
                                 preflight_timeout_seconds=12.0, bandwidth_probe_payload_bytes=2048)
    fake = FakeExecutorGraph()
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: fake)
    client = TestClient(create_app(custom))
    wait_job(client, client.post("/api/experiments", json=LATENCY_BODY).json()["job_id"])
    state = fake.states[0]
    assert (state["cooldown_seconds"], state["recovery_window_seconds"],
            state["preflight_timeout_seconds"], state["bandwidth_probe_payload_bytes"]) == (
        5.0, 40.0, 12.0, 2048)
    s = client.get("/api/settings").json()
    assert s["recovery_window_seconds"] == 40.0 and s["cooldown_seconds"] == 5.0


def test_reliability_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from stacktester.server.config import load_settings
    monkeypatch.setenv("STACKTESTER_COOLDOWN_SECONDS", "7.5")
    monkeypatch.setenv("STACKTESTER_RECOVERY_WINDOW_SECONDS", "not-a-number")
    monkeypatch.setenv("STACKTESTER_PREFLIGHT_TIMEOUT_SECONDS", "-4")
    monkeypatch.setenv("STACKTESTER_BANDWIDTH_PAYLOAD_BYTES", "999999")
    s = load_settings()
    assert s.cooldown_seconds == 7.5
    assert s.recovery_window_seconds == executor_mod.DEFAULT_RECOVERY_WINDOW_SECONDS  # invalid
    assert s.preflight_timeout_seconds == 0.0                                       # clamped
    assert s.bandwidth_probe_payload_bytes == 8192                                  # clamped


def test_stage_rules_track_real_executor_log_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    """Feed the executor's actual log messages through the dashboard's stage rules."""
    import logging
    from stacktester.server.jobs import _STAGE_RULES

    def probe(url: str, svc: str, key: str, **kw: Any) -> dict[str, Any]:
        ts = executor_mod.datetime.now(executor_mod.timezone.utc).isoformat()
        return {"success": True, "observations": [
            {"method": m, "success": True, "response_time_ms": 5.0, "timestamp": ts}
            for m in ("PUT", "GET")]}

    monkeypatch.setattr(executor_mod, "probe_service", probe)
    monkeypatch.setattr(executor_mod, "_inject_toxic", lambda *a: None)
    monkeypatch.setattr(executor_mod, "_remove_toxic", lambda *a: None)
    monkeypatch.setattr(executor_mod, "_check_health", lambda url: (ServiceStatus.HEALTHY, {}))
    messages: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    handler = Capture()
    executor_mod.logger.addHandler(handler)
    try:
        exp = {"experiment_id": "exp-1", "target_service": "redis", "fault_type": "latency",
               "duration_seconds": 0, "rationale": "r", "expected_impact": "e",
               "risk_level": "low", "rollback": "u", "latency_ms": 100}
        executor_mod.node_execute_experiment({
            "experiments": [exp], "current_index": 0, "results": [], "api_base_url": "http://a",
            "recovery_window_seconds": 0, "recovery_probe_interval_seconds": 0,
            "last_cleanup_monotonic": executor_mod.time.monotonic(), "cooldown_seconds": 0.01,
        })
        executor_mod.node_final_cleanup({"proxy_api_map": {"redis": "http://t"}})
    finally:
        executor_mod.logger.removeHandler(handler)

    stages: list[str] = []
    for msg in messages:
        for pattern, stage in _STAGE_RULES:
            if pattern.match(msg) and (not stages or stages[-1] != stage):
                stages.append(stage)
    assert stages == ["preflight", "cooldown", "preflight", "baseline", "injecting_fault",
                      "during_fault", "health_check", "cleanup", "recovery", "verifying_cleanup"]


def test_shutdown_sweep_runs_only_for_active_execution(
    settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(settings)
    jobs, store = app.state.jobs, app.state.store
    assert jobs.emergency_cleanup() is None                       # nothing running → no sweep

    calls: list[Any] = []

    def sweep(proxy_map: dict[str, str], partitioned: set) -> dict[str, Any]:
        calls.append((dict(proxy_map), set(partitioned)))
        return {"clean": True, "warnings": [], "fixed": [], "instances": []}

    monkeypatch.setattr(executor_mod, "_sweep_instances", sweep)
    plan = {"summary": "s", "total_experiments": 2, "execution_order": ["p1", "l1"], "experiments": [
        {"experiment_id": "p1", "target_service": "postgres", "fault_type": "partition"},
        {"experiment_id": "l1", "target_service": "redis", "fault_type": "latency"}]}
    store.save_run({"run_id": "run-s", "source": "dashboard", "status": "running",
                    "created_at": "t", "results": [], "plan": plan})
    job = jobs._new_job("execution", {"run_id": "run-s"}, job_id="run-s")
    jobs._update(job, status="running", current_experiment="p1")

    audit = jobs.emergency_cleanup()
    assert audit["trigger"] == "server_shutdown" and audit["clean"] is True
    assert calls == [(settings.proxy_api_map, {("http://127.0.0.1:9", "postgres")})]
    assert store.get_run("run-s")["cleanup_audit"]["trigger"] == "server_shutdown"


def test_lifespan_shutdown_invokes_sweep(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_app(settings)
    called: list[bool] = []
    monkeypatch.setattr(app.state.jobs, "emergency_cleanup", lambda: called.append(True))
    with TestClient(app) as c:
        assert c.get("/api/health").status_code == 200
        assert called == []
    assert called == [True]


def test_plan_detail_includes_review_warnings_without_rewriting(
    client: TestClient, settings: Settings,
) -> None:
    plans = settings.data_dir / "plans"
    plans.mkdir(parents=True)
    test_plan = {"summary": "s", "total_experiments": 1, "execution_order": ["b1"], "warnings": [],
                 "experiments": [{"experiment_id": "b1", "target_service": "redis",
                                  "fault_type": "bandwidth", "duration_seconds": 30,
                                  "rationale": "r", "expected_impact": "more cache misses",
                                  "risk_level": "medium", "rollback": "remove", "rate_kb": 10}]}
    record = {"plan_id": "plan-r", "status": "draft", "created_at": "t", "test_plan": test_plan}
    (plans / "plan-r.json").write_text(json.dumps(record), encoding="utf-8")
    before = (plans / "plan-r.json").read_bytes()
    body = client.get("/api/plans/plan-r").json()
    assert any("cache misses" in w for w in body["review_warnings"])
    assert body["test_plan"]["warnings"] == []
    assert (plans / "plan-r.json").read_bytes() == before


def test_plan_records_from_earlier_versions_load_under_the_current_key(
    client: TestClient, settings: Settings,
) -> None:
    """Plan files written before the terminology migration keep working and are not rewritten."""
    from stacktester.server.store import LEGACY_PLAN_KEY, PLAN_KEY

    plans = settings.data_dir / "plans"
    plans.mkdir(parents=True)
    body = {"summary": "s", "total_experiments": 1, "execution_order": ["l1"], "warnings": [],
            "experiments": [{"experiment_id": "l1", "target_service": "redis",
                             "fault_type": "latency", "duration_seconds": 30, "rationale": "r",
                             "expected_impact": "slower reads", "risk_level": "low",
                             "rollback": "remove", "latency_ms": 200}]}
    record = {"plan_id": "plan-legacy", "status": "draft", "created_at": "t", LEGACY_PLAN_KEY: body}
    path = plans / "plan-legacy.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    before = path.read_bytes()

    detail = client.get("/api/plans/plan-legacy").json()
    assert detail[PLAN_KEY]["experiments"][0]["experiment_id"] == "l1"
    assert LEGACY_PLAN_KEY not in detail
    listed = {p["plan_id"]: p for p in client.get("/api/plans").json()}
    assert listed["plan-legacy"]["total_experiments"] == 1
    assert path.read_bytes() == before  # reading never rewrites the stored file

    assert client.post("/api/plans/plan-legacy/approve").status_code == 200
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["status"] == "approved" and stored[PLAN_KEY] == body
    assert LEGACY_PLAN_KEY not in stored


# ── Analyzer provenance, validation and configuration ───────

def test_legacy_rca_without_metadata_stays_readable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    rid = run_one(client)
    fake_analysis(monkeypatch)   # a record shaped like those stored before provenance existed
    wait_job(client, client.post(f"/api/experiments/{rid}/analyze").json()["job_id"])
    row = client.get("/api/experiments").json()[0]
    assert row["rca_status"] == "completed" and row["rca_validation_status"] is None
    rca = client.get(f"/api/experiments/{row['id']}").json()["rca"]
    assert rca["rca_markdown"] == FULL_RCA
    assert "analyzer" not in rca and "validation" not in rca   # nothing invented for old reports


def test_dashboard_analysis_uses_central_factory_and_records_source(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from stacktester import llm_config

    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    wait_job(client, client.post("/api/experiments", json=LATENCY_BODY).json()["job_id"])
    rid = client.get("/api/experiments").json()[0]["id"]

    class Resp:
        content = FULL_RCA
        usage_metadata = {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150}
        response_metadata = {"id": "chatcmpl-1", "model_name": "gpt-4.1-mini-2025"}

    built: list[Any] = []

    class FakeModel:
        def invoke(self, messages: list[Any]) -> Resp:
            return Resp()

    def factory(config: Any = None, env: Any = None) -> FakeModel:
        built.append(config)
        return FakeModel()

    monkeypatch.setattr(llm_config, "create_analyzer_model", factory)
    monkeypatch.setenv("STACKTESTER_ANALYZER_MODEL", "gpt-4.1-mini")
    job = client.post(f"/api/experiments/{rid}/analyze").json()
    assert wait_job(client, job["job_id"])["status"] == "completed"

    assert len(built) == 1 and built[0].model == "gpt-4.1-mini"
    rca = client.get(f"/api/experiments/{rid}").json()["rca"]
    assert rca["source"] == "dashboard" and rca["analyzer"]["source"] == "dashboard"
    assert rca["analyzer"]["model"] == "gpt-4.1-mini"
    assert rca["analyzer"]["usage"]["total_tokens"] == 150
    assert rca["validation_status"] in ("passed", "passed_with_warnings", "failed")
    assert rca["validation"]["checks"]
    assert rca["evidence_summary"]["log_window"]["applied"] is True
    assert client.get("/api/experiments").json()[0]["rca_validation_status"] == rca["validation_status"]


def test_dashboard_analysis_without_key_records_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    wait_job(client, client.post("/api/experiments", json=LATENCY_BODY).json()["job_id"])
    rid = client.get("/api/experiments").json()[0]["id"]
    job = wait_job(client, client.post(f"/api/experiments/{rid}/analyze").json()["job_id"])
    assert job["status"] == "failed" and "OPENAI_API_KEY is not set" in job["error"]
    detail = client.get(f"/api/experiments/{rid}").json()
    assert detail["rca"]["status"] == "failed" and detail["can_analyze"] is True
    assert detail["rca"]["analyzer"]["source"] == "dashboard"


# ── Explicit ("Start Analysis") workflow ────────────────────

def test_execution_saves_evidence_and_never_starts_the_analyzer(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import stacktester.analyzer as analyzer_mod

    def must_not_run(**kwargs: Any) -> Any:
        raise AssertionError("the executor must not start an analysis")
    monkeypatch.setattr(analyzer_mod, "analyze_experiment", must_not_run)
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    rid = run_one(client)

    run = json.loads(next((settings.data_dir / "runs").glob("run-*.json")).read_text(encoding="utf-8"))
    eid = run["results"][0]["experiment_id"]
    assert run["status"] == "completed" and run.get("analyses") == {}
    assert run["evidence"][eid]["services"]["api"]["lines"]           # logs persisted with the run
    assert run["evidence"][eid]["window"]["applied"] is True

    detail = client.get(f"/api/experiments/{rid}").json()
    assert detail["analysis_status"] == "not_started" and detail["can_analyze"] is True
    assert detail["evidence"]["saved"] is True and detail["evidence"]["services"]["api"]["lines"] == 2
    assert set(detail["evidence"]["services"]["api"]) == {"status", "lines"}   # counts only, no log text
    assert not [j for j in client.get("/api/jobs").json() if j["kind"] == "analysis"]
    assert "analyzer" not in {a["agent"] for a in client.get("/api/dashboard/summary").json()["activity"]}


def test_start_analysis_loads_saved_evidence_and_reports_real_stages(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_exec = FakeExecutorGraph()
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: fake_exec)
    rid = run_one(client)
    run = json.loads(next((settings.data_dir / "runs").glob("run-*.json")).read_text(encoding="utf-8"))
    eid = run["results"][0]["experiment_id"]

    calls: list[dict[str, Any]] = []
    stages_seen: list[str] = []
    fake_analysis(monkeypatch, calls)
    from stacktester.server import jobs as jobs_mod
    original_update = jobs_mod.JobManager._update

    def spy(self: Any, job: dict[str, Any], **changes: Any) -> None:
        if job["kind"] == "analysis" and "stage" in changes:
            stages_seen.append(changes["stage"])
        original_update(self, job, **changes)
    monkeypatch.setattr(jobs_mod.JobManager, "_update", spy)

    job = client.post(f"/api/experiments/{rid}/analyze").json()
    assert job["kind"] == "analysis" and job["stages"][0] == "initializing"
    done = wait_job(client, job["job_id"])
    assert done["status"] == "completed" and done["stage"] == "completed"
    assert calls[0]["saved_logs"] == run["evidence"][eid]             # the executor's saved evidence
    assert calls[0]["result"] == run["results"][0]
    assert stages_seen[:6] == ["loading_evidence", "evaluating_metrics", "examining_logs",
                               "generating_rca", "validating", "saving"]
    assert len(fake_exec.states) == 1                                   # nothing re-executed

    status = client.get(f"/api/experiments/{rid}/analysis").json()
    assert status["analysis_status"] == "completed" and status["job"] is None
    assert status["rca"]["status"] == "completed" and status["can_analyze"] is False


def test_duplicate_analysis_requests_are_rejected_while_running(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import stacktester.analyzer as analyzer_mod

    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph())
    rid = run_one(client)
    release, entered = threading.Event(), threading.Event()
    calls: list[str] = []

    def slow(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["experiment"].experiment_id)
        kwargs["progress"]("generating_rca")
        entered.set()
        release.wait(5)
        return {"experiment_id": kwargs["experiment"].experiment_id, "rca_markdown": FULL_RCA,
                "report_path": "reports/stacktester_report_x.md", "missing_sections": []}
    monkeypatch.setattr(analyzer_mod, "analyze_experiment", slow)

    first = client.post(f"/api/experiments/{rid}/analyze")
    assert first.status_code == 200
    assert entered.wait(5)
    second = client.post(f"/api/experiments/{rid}/analyze")
    assert second.status_code == 409 and "already running" in second.json()["detail"]

    status = client.get(f"/api/experiments/{rid}/analysis").json()
    assert status["analysis_status"] == "running" and status["can_analyze"] is False
    assert status["job"]["job_id"] == first.json()["job_id"] and status["job"]["stage"] == "generating_rca"
    assert client.get("/api/experiments").json()[0]["analysis_status"] == "running"

    release.set()
    assert wait_job(client, first.json()["job_id"])["status"] == "completed"
    assert calls == [calls[0]]                                         # exactly one analysis ran
    assert client.get(f"/api/experiments/{rid}/analysis").json()["analysis_status"] == "completed"


def test_analysis_waits_until_execution_and_cleanup_verification_finish(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pause = threading.Event()
    monkeypatch.setattr(executor_mod, "build_executor_graph", lambda: FakeExecutorGraph(after_result=pause))
    job = client.post("/api/experiments", json=LATENCY_BODY).json()
    deadline = time.time() + 5
    while not client.get("/api/experiments").json() and time.time() < deadline:
        time.sleep(0.02)
    rid = client.get("/api/experiments").json()[0]["id"]
    detail = client.get(f"/api/experiments/{rid}").json()
    assert detail["can_analyze"] is False and "still running" in detail["analyze_unavailable_reason"]
    assert client.post(f"/api/experiments/{rid}/analyze").status_code == 409
    pause.set()
    wait_job(client, job["job_id"])
    assert client.get(f"/api/experiments/{rid}").json()["can_analyze"] is True


def test_runs_recorded_before_saved_evidence_fall_back_to_docker_logs(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = settings.data_dir / "runs"
    runs.mkdir(parents=True)
    result = make_result("old-exp")
    plan = {"summary": "s", "total_experiments": 1, "execution_order": ["old-exp"],
            "experiments": [{"experiment_id": "old-exp", "target_service": "redis",
                             "fault_type": "latency", "duration_seconds": 20, "rationale": "r",
                             "expected_impact": "slower", "risk_level": "low", "rollback": "remove",
                             "latency_ms": 300}]}
    (runs / "run-old.json").write_text(json.dumps({
        "run_id": "run-old", "source": "dashboard", "name": "old", "status": "completed",
        "created_at": "2026-12-03T10:00:00+00:00", "plan": plan, "results": [result],
        "analyses": {}}, default=str), encoding="utf-8")
    calls: list[dict[str, Any]] = []
    fake_analysis(monkeypatch, calls)
    rid = client.get("/api/experiments").json()[0]["id"]
    assert client.get(f"/api/experiments/{rid}").json()["evidence"] == {"saved": False}
    assert wait_job(client, client.post(f"/api/experiments/{rid}/analyze").json()["job_id"])["status"] == "completed"
    logs = calls[0]["saved_logs"]
    assert any("not saved when the experiment ran" in lim for lim in logs.limitations)


def test_previously_completed_reports_stay_accessible_and_are_not_regenerated(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = settings.data_dir / "runs"
    runs.mkdir(parents=True)
    result = make_result("done-exp")
    plan = {"summary": "s", "total_experiments": 1, "execution_order": ["done-exp"],
            "experiments": [{"experiment_id": "done-exp", "target_service": "redis",
                             "fault_type": "latency", "duration_seconds": 20, "rationale": "r",
                             "expected_impact": "slower", "risk_level": "low", "rollback": "remove",
                             "latency_ms": 300}]}
    analysis = {"status": "completed", "rca_markdown": FULL_RCA, "report_path": None,
                "missing_sections": [], "generated_at": "2026-12-03T10:01:00+00:00", "source": "executor"}
    path = runs / "run-done.json"
    path.write_text(json.dumps({
        "run_id": "run-done", "source": "dashboard", "name": "done", "status": "completed",
        "created_at": "2026-12-03T10:00:00+00:00", "plan": plan, "results": [result],
        "analyses": {"done-exp": analysis}}, default=str), encoding="utf-8")
    before = path.read_bytes()

    import stacktester.analyzer as analyzer_mod
    monkeypatch.setattr(analyzer_mod, "analyze_experiment",
                        lambda **kw: (_ for _ in ()).throw(AssertionError("must not regenerate")))
    row = client.get("/api/experiments").json()[0]
    assert row["analysis_status"] == "completed" and row["rca_status"] == "completed"
    detail = client.get(f"/api/experiments/{row['id']}").json()
    assert detail["rca"]["rca_markdown"] == FULL_RCA and detail["can_analyze"] is False
    assert client.post(f"/api/experiments/{row['id']}/analyze").status_code == 409
    report_id = detail["rca"]["report_id"]
    assert client.get(f"/api/reports/{report_id}/download").text.endswith(FULL_RCA)
    assert path.read_bytes() == before


def test_settings_reflect_runtime_analyzer_configuration(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-secret")
    monkeypatch.setenv("STACKTESTER_ANALYZER_MODEL", "gpt-4.1-mini")
    monkeypatch.setenv("STACKTESTER_ANALYZER_TEMPERATURE", "0.1")
    res = client.get("/api/settings")
    body = res.json()
    assert "sk-test-secret" not in res.text
    a = body["analyzer"]
    assert (a["provider"], a["model"], a["temperature"]) == ("openai", "gpt-4.1-mini", 0.1)
    assert a["sources"]["model"] == "env" and a["api_key_configured"] is True
    assert a["restart_required"] is True and a["editable"] is False
    assert body["analyzer_model"] == "gpt-4.1-mini"

    monkeypatch.setenv("STACKTESTER_ANALYZER_TEMPERATURE", "nope")
    a = client.get("/api/settings").json()["analyzer"]
    assert a["valid"] is False and "STACKTESTER_ANALYZER_TEMPERATURE" in a["error"]
