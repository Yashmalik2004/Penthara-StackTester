"""Plan generation lifecycle: stale-generation reconciliation, cancellation and
plan deletion in the dashboard control plane (stacktester/server).

The LLM planner is replaced with fakes whose timing is controlled by events, so
no network or OpenAI access is needed.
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

from stacktester import planner as planner_mod  # noqa: E402
from stacktester.server import store as store_mod  # noqa: E402
from stacktester.server.app import create_app  # noqa: E402
from stacktester.server.config import Settings  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
COMPOSE = "services:\n  api:\n    build: .\n"
EXAMPLE_PLAN = json.loads((REPO / "examples" / "redis-latency-plan.json").read_text(encoding="utf-8"))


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


class GatedPlanner:
    """Fake planner graph that blocks until released (or fails when told to)."""

    def __init__(self, fail: str | None = None) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.fail = fail

    def invoke(self, state: dict[str, Any]) -> dict[str, Any]:
        self.started.set()
        try:
            assert self.release.wait(10), "test never released the fake planner"
            if self.fail:
                raise RuntimeError(self.fail)
            return {"test_plan": EXAMPLE_PLAN}
        finally:
            self.finished.set()


def wait_job(client: TestClient, job_id: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("completed", "failed", "cancelled"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


def start_generation(client: TestClient, monkeypatch: pytest.MonkeyPatch,
                     fake: GatedPlanner) -> tuple[str, str]:
    monkeypatch.setattr(planner_mod, "build_planner_graph", lambda: fake)
    r = client.post("/api/planner/analyze", json={"compose_yaml": COMPOSE}).json()
    assert fake.started.wait(5)
    return r["plan"]["plan_id"], r["job"]["job_id"]


def write_plan(settings: Settings, plan_id: str, **fields: Any) -> Path:
    plans = settings.data_dir / "plans"
    plans.mkdir(parents=True, exist_ok=True)
    plan = {"plan_id": plan_id, "source": "planner", "status": "draft", "filename": "dc.yml",
            "created_at": "2026-12-03T11:50:20+00:00", "updated_at": "2026-12-03T11:50:20+00:00",
            "approved_at": None, "run_ids": [], "error": None, "test_plan": EXAMPLE_PLAN,
            "services": {}, "dependency_graph": {}, "graph_summary": "", "critical_services": []}
    plan.update(fields)
    path = plans / f"{plan_id}.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return path


# ── 1. stale-generation detection ────────────────────────────

def test_orphaned_generating_plan_is_reconciled_on_startup(settings: Settings) -> None:
    """A plan left 'generating' by a previous process (the reported bug)."""
    path = write_plan(settings, "plan-old", status="generating", test_plan=None)
    own_tmp = path.parent / "plan-old.json.0cbc8eb3.tmp"
    own_tmp.write_text("{}", encoding="utf-8")
    other_tmp = path.parent / "plan-other.json.0cbc8eb3.tmp"   # belongs to another plan
    unrelated = path.parent / "notes.tmp"
    other_tmp.write_text("{}", encoding="utf-8")
    unrelated.write_text("x", encoding="utf-8")
    write_plan(settings, "plan-done")

    client = TestClient(create_app(settings))
    plan = client.get("/api/plans/plan-old").json()
    assert plan["status"] == "failed"
    assert plan["failure_reason"] == "orphaned_generation"
    assert "interrupted" in plan["error"] and "no active Resilience Planning Agent job" in plan["error"]
    assert not own_tmp.exists()
    assert other_tmp.exists() and unrelated.exists()            # never touched
    assert client.get("/api/plans/plan-done").json()["status"] == "draft"
    listed = {p["plan_id"]: p for p in client.get("/api/plans").json()}
    assert listed["plan-old"]["status"] == "failed" and listed["plan-old"]["generation_active"] is False


def test_generation_whose_job_ended_without_saving_is_reconciled(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same process: the job finished but its status write never landed."""
    fake = GatedPlanner(fail="OpenAIError: Missing credentials")
    real = store_mod.Store.transition_plan

    def lost_write(self, plan_id, from_statuses, job_id=None, **changes):
        if changes.get("status") == "failed" and changes.get("failure_reason") == "generation_error":
            raise PermissionError(13, "file in use")       # what happened on Windows
        return real(self, plan_id, from_statuses, job_id, **changes)

    monkeypatch.setattr(store_mod.Store, "transition_plan", lost_write)
    plan_id, job_id = start_generation(client, monkeypatch, fake)
    fake.release.set()
    assert wait_job(client, job_id)["status"] == "failed"
    monkeypatch.setattr(store_mod.Store, "transition_plan", real)
    plan = client.get(f"/api/plans/{plan_id}").json()
    assert plan["status"] == "failed" and "file in use" in plan["error"]


# ── 2. active generation is not touched ──────────────────────

def test_active_generation_is_not_marked_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = GatedPlanner()
    plan_id, job_id = start_generation(client, monkeypatch, fake)
    for _ in range(3):                                   # repeated reconciliation passes
        assert client.get(f"/api/plans/{plan_id}").json()["status"] == "generating"
        listed = {p["plan_id"]: p for p in client.get("/api/plans").json()}
        assert listed[plan_id]["generation_active"] is True
    fake.release.set()
    assert wait_job(client, job_id)["status"] == "completed"
    plan = client.get(f"/api/plans/{plan_id}").json()
    assert plan["status"] == "draft" and plan["test_plan"]["experiments"]


# ── 3. failure is persisted ─────────────────────────────────

def test_failed_generation_persists_terminal_status(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = GatedPlanner(fail="Missing OPENAI_API_KEY")
    plan_id, job_id = start_generation(client, monkeypatch, fake)
    fake.release.set()
    assert wait_job(client, job_id)["status"] == "failed"
    stored = json.loads((settings.data_dir / "plans" / f"{plan_id}.json").read_text(encoding="utf-8"))
    assert stored["status"] == "failed" and "Missing OPENAI_API_KEY" in stored["error"]
    assert stored["failure_reason"] == "generation_error"
    assert not list((settings.data_dir / "plans").glob("*.tmp"))


def test_atomic_write_retries_transient_rename_failure_and_leaves_no_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_replace = store_mod.os.replace
    calls = {"n": 0}

    def flaky(src, dst):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise PermissionError(13, "sharing violation")
        real_replace(src, dst)

    monkeypatch.setattr(store_mod.os, "replace", flaky)
    monkeypatch.setattr(store_mod.time, "sleep", lambda s: None)
    target = tmp_path / "p.json"
    store_mod._write_json(target, {"status": "failed"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "failed"}
    assert not list(tmp_path.glob("*.tmp"))

    monkeypatch.setattr(store_mod.os, "replace", lambda s, d: (_ for _ in ()).throw(
        PermissionError(13, "still locked")))
    with pytest.raises(PermissionError):
        store_mod._write_json(target, {"status": "other"})
    assert not list(tmp_path.glob("*.tmp"))                 # own tmp removed on failure
    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "failed"}


# ── 4. cancellation ─────────────────────────────────────────

def test_cancel_stops_generation_and_cleans_its_temp_files(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = GatedPlanner()
    plan_id, job_id = start_generation(client, monkeypatch, fake)
    plans_dir = settings.data_dir / "plans"
    own_tmp = plans_dir / f"{plan_id}.json.deadbeef.tmp"
    other_tmp = plans_dir / "plan-other.json.deadbeef.tmp"
    own_tmp.write_text("{}", encoding="utf-8")
    other_tmp.write_text("{}", encoding="utf-8")

    r = client.post(f"/api/plans/{plan_id}/cancel")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "cancelled" and body["job_stopped"] is True
    assert body["removed_temp_files"] == [own_tmp.name]
    assert not own_tmp.exists() and other_tmp.exists()

    # The job stops without waiting for the (still blocked) LLM call.
    job = wait_job(client, job_id, timeout=2)
    assert job["status"] == "cancelled" and not fake.finished.is_set()

    # A late LLM result can never overwrite the cancellation.
    fake.release.set()
    assert fake.finished.wait(5)
    time.sleep(0.1)
    plan = client.get(f"/api/plans/{plan_id}").json()
    assert plan["status"] == "cancelled" and plan["test_plan"] is None
    assert client.get(f"/api/jobs/{job_id}").json()["status"] == "cancelled"
    assert client.post(f"/api/plans/{plan_id}/approve").status_code == 409


# ── 5. completed plans cannot be cancelled ──────────────────

@pytest.mark.parametrize("status", ["draft", "approved", "executed", "failed", "cancelled"])
def test_non_generating_plans_cannot_be_cancelled(
    client: TestClient, settings: Settings, status: str,
) -> None:
    path = write_plan(settings, "plan-x", status=status)
    before = path.read_bytes()
    r = client.post("/api/plans/plan-x/cancel")
    assert r.status_code == 409 and status in r.json()["detail"]
    assert path.read_bytes() == before                      # untouched


def test_cancel_after_generation_completed_is_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = GatedPlanner()
    plan_id, job_id = start_generation(client, monkeypatch, fake)
    fake.release.set()
    assert wait_job(client, job_id)["status"] == "completed"
    assert client.post(f"/api/plans/{plan_id}/cancel").status_code == 409
    plan = client.get(f"/api/plans/{plan_id}").json()
    assert plan["status"] == "draft" and plan["test_plan"]["experiments"]


def test_cancel_validates_ids(client: TestClient) -> None:
    assert client.post("/api/plans/missing-plan/cancel").status_code == 404
    assert client.post("/api/plans/..%2Fsecrets/cancel").status_code in (400, 404)
    assert client.post("/api/plans/bad$id/cancel").status_code == 400


# ── 6/7. deletion removes only the selected plan ────────────

def test_delete_removes_only_selected_plan_and_preserves_runs_and_reports(
    client: TestClient, settings: Settings,
) -> None:
    target = write_plan(settings, "plan-a", run_ids=["run-1"])
    keep = write_plan(settings, "plan-b")
    plans_dir = target.parent
    own_tmp = plans_dir / "plan-a.json.0123abcd.tmp"
    lookalike = plans_dir / "plan-a.json.backup"               # not a writer tmp file
    other_tmp = plans_dir / "plan-b.json.0123abcd.tmp"
    for f in (own_tmp, lookalike, other_tmp):
        f.write_text("{}", encoding="utf-8")
    runs = settings.data_dir / "runs"
    runs.mkdir(parents=True)
    run_file = runs / "run-1.json"
    run_file.write_text(json.dumps({"run_id": "run-1", "plan_id": "plan-a", "status": "completed",
                                    "created_at": "t", "results": [], "plan": EXAMPLE_PLAN}),
                        encoding="utf-8")
    report = settings.reports_dir / "stacktester_report_exp-1.md"
    report.write_text("# RCA", encoding="utf-8")
    exec_report = settings.project_root / "execution_report.json"
    exec_report.write_text("{}", encoding="utf-8")
    compose_before = settings.compose_file.read_bytes()
    run_before = run_file.read_bytes()

    r = client.delete("/api/plans/plan-a")
    assert r.status_code == 200
    assert sorted(r.json()["removed_files"]) == sorted(["plan-a.json", own_tmp.name])
    assert not target.exists() and not own_tmp.exists()
    assert keep.exists() and other_tmp.exists() and lookalike.exists()
    assert run_file.read_bytes() == run_before and report.exists() and exec_report.exists()
    assert settings.compose_file.read_bytes() == compose_before
    assert plans_dir.is_dir()
    assert [p["plan_id"] for p in client.get("/api/plans").json()] == ["plan-b"]
    assert client.get("/api/runs/run-1").status_code == 200   # run still viewable


@pytest.mark.parametrize("status", ["draft", "approved", "executed", "failed", "cancelled"])
def test_completed_and_abandoned_plans_can_be_deleted(
    client: TestClient, settings: Settings, status: str,
) -> None:
    write_plan(settings, "plan-z", status=status)
    assert client.delete("/api/plans/plan-z").status_code == 200
    assert client.get("/api/plans/plan-z").status_code == 404


def test_orphaned_generating_plan_can_be_deleted(settings: Settings) -> None:
    write_plan(settings, "plan-orphan", status="generating", test_plan=None)
    client = TestClient(create_app(settings))
    assert client.delete("/api/plans/plan-orphan").status_code == 200


# ── 8. nonexistent plans ────────────────────────────────────

def test_deleting_missing_or_already_deleted_plan_is_safe(
    client: TestClient, settings: Settings,
) -> None:
    assert client.delete("/api/plans/plan-nope").status_code == 404
    write_plan(settings, "plan-once")
    assert client.delete("/api/plans/plan-once").status_code == 200
    r = client.delete("/api/plans/plan-once")
    assert r.status_code == 404 and "already" in r.json()["detail"]
    assert client.delete("/api/plans/bad$id").status_code == 400


# ── 9. generating plans need cancellation first ─────────────

def test_generating_plan_cannot_be_deleted_until_cancelled(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = GatedPlanner()
    plan_id, job_id = start_generation(client, monkeypatch, fake)
    r = client.delete(f"/api/plans/{plan_id}")
    assert r.status_code == 409 and "Cancel" in r.json()["detail"]
    assert (settings.data_dir / "plans" / f"{plan_id}.json").exists()

    assert client.post(f"/api/plans/{plan_id}/cancel").status_code == 200
    assert wait_job(client, job_id)["status"] == "cancelled"
    assert client.delete(f"/api/plans/{plan_id}").status_code == 200
    fake.release.set()
    assert fake.finished.wait(5)
    time.sleep(0.1)
    # The abandoned worker must not resurrect the deleted plan.
    assert not (settings.data_dir / "plans" / f"{plan_id}.json").exists()


def test_cors_allows_delete(client: TestClient) -> None:
    r = client.options("/api/plans/plan-a", headers={
        "Origin": "http://localhost:5173", "Access-Control-Request-Method": "DELETE"})
    assert r.status_code == 200 and "DELETE" in r.headers["access-control-allow-methods"]
