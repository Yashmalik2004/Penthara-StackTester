"""FastAPI control plane for the StackTester dashboard.

    uvicorn stacktester.server.main:app --port 8090     (run from the repo root)

Every route delegates to existing modules:
  planner    → stacktester.planner (graph + its parse/graph nodes)
  executor   → stacktester.executor.build_executor_graph
  analyzer   → stacktester.analyzer.analyze_experiment / missing_sections
  scoring    → read from ExperimentResult.resilience_assessment (never recomputed)
"""
from __future__ import annotations

import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError

from stacktester.analyzer import REQUIRED_SECTIONS, missing_sections
from stacktester.llm_config import settings_view as analyzer_settings_view
from stacktester.models import ResilienceTest, ResilienceTestPlan, FaultType
from stacktester.planner import review_plan
from stacktester.probe import PROBE_ENDPOINTS
from stacktester.server.config import Settings, load_settings
from stacktester.server.health import health_snapshot
from stacktester.evidence import saved_evidence_overview
from stacktester.server.jobs import EXECUTION_STAGES, AnalysisInProgress, JobManager
from stacktester.server.schemas import (
    FAULT_PARAMETERS,
    OPTIONAL_PARAMETERS,
    AnalysisStatusView,
    BatchCreate,
    BatchView,
    RevalidationResult,
    ComposeInput,
    ExperimentCreate,
    ExperimentDetail,
    ExperimentSummary,
    JobView,
    ReportDetail,
    ReportSummary,
)
from stacktester.server.store import (
    LEGACY_RUN_ID,
    REPORT_PREFIXES,
    Store,
    is_safe_id,
    new_id,
    record_id,
    utc_now,
)

logger = logging.getLogger("stacktester.server")
VERSION = "0.1.0"
_EXP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_YAML_ALIASES = 200
FILE_REPORT_PREFIX = "file:"
CONSOLIDATED_REPORT_PREFIX = "consolidated:"


# ── Compose validation (content is only parsed, never executed or written) ──

def validate_compose(raw: str, settings: Settings) -> str:
    if len(raw.encode("utf-8")) > settings.max_compose_bytes:
        raise HTTPException(413, f"Compose file exceeds {settings.max_compose_bytes // 1024} KB.")
    try:
        aliases = sum(1 for ev in yaml.parse(raw) if isinstance(ev, yaml.AliasEvent))
        if aliases > MAX_YAML_ALIASES:
            raise HTTPException(422, "Compose file uses too many YAML aliases.")
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise HTTPException(422, f"Invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(422, "Compose file must be a YAML mapping.")
    services = data.get("services")
    if not isinstance(services, dict) or not services:
        raise HTTPException(422, "Compose file must define a non-empty 'services' mapping.")
    for name, cfg in services.items():
        if not isinstance(name, str) or not (cfg is None or isinstance(cfg, dict)):
            raise HTTPException(422, f"Service '{name}' must be a mapping.")
    return raw


def parse_infrastructure(raw: str) -> dict[str, Any]:
    """Deterministic part of the planner: its own parse and graph nodes."""
    from stacktester.planner import node_build_graph, node_parse_compose

    parsed = node_parse_compose({"compose_raw": raw})
    if parsed.get("error"):
        raise HTTPException(422, parsed["error"])
    graph = node_build_graph({"services": parsed["services"]})
    return {
        "services": parsed["services"],
        "dependency_graph": graph["dependency_graph"],
        "graph_summary": graph["graph_summary"],
        "critical_services": _critical(graph["dependency_graph"]),
    }


def _critical(graph: dict[str, Any]) -> list[str]:
    rev = graph.get("reverse_adjacency") or {}
    return sorted((s for s in rev if rev[s]), key=lambda s: len(rev[s]), reverse=True)


# ── Plan validation before execution ─────────────────────────

def validate_plan_for_execution(plan: dict[str, Any], settings: Settings) -> ResilienceTestPlan:
    try:
        model = ResilienceTestPlan(**plan)
    except ValidationError as exc:
        raise HTTPException(422, f"Plan does not match the ResilienceTestPlan model: {exc.errors()[:3]}") from exc
    ids = {e.experiment_id for e in model.experiments}
    problems = []
    for exp in model.experiments:
        if not _EXP_ID_RE.match(exp.experiment_id):
            problems.append(f"unsafe experiment_id '{exp.experiment_id}'")
        if exp.target_service not in settings.proxy_api_map:
            problems.append(f"{exp.experiment_id}: target '{exp.target_service}' has no Toxiproxy mapping "
                            f"(supported: {', '.join(settings.proxy_api_map)})")
        if not 1 <= exp.duration_seconds <= settings.max_duration_seconds:
            problems.append(f"{exp.experiment_id}: duration must be 1–{settings.max_duration_seconds}s")
    runnable = [e for e in model.execution_order if e in ids]
    if not runnable:
        problems.append("execution_order does not reference any experiment")
    if problems:
        raise HTTPException(422, "; ".join(problems))
    return model


# ── Projection helpers (read-only views over stored results) ──

def _rca_for(store: Store, run: dict[str, Any], experiment_id: str) -> dict[str, Any] | None:
    analysis = (run.get("analyses") or {}).get(experiment_id)
    if analysis:
        return {**analysis, "report_id": record_id(run["run_id"], experiment_id), "kind": "run"}
    if run.get("source") == "legacy":
        for prefix in REPORT_PREFIXES:
            path = store.report_file(f"{prefix}{experiment_id}.md")
            if path:
                text = path.read_text(encoding="utf-8")
                return {
                    "status": "completed", "rca_markdown": text, "report_path": str(path),
                    "missing_sections": missing_sections(text),
                    "generated_at": store.report_generated_at(text, path.stat().st_mtime),
                    "source": "file", "report_id": FILE_REPORT_PREFIX + path.name, "kind": "file",
                }
    return None


def _analysis_status(rca: dict[str, Any] | None, running: bool) -> str:
    """not_started → running → completed | failed (a failed analysis can be started again)."""
    if running:
        return "running"
    if rca and rca.get("status") in ("completed", "failed"):
        return rca["status"]
    return "not_started"


def _ineligible_reason(run: dict[str, Any], config: dict[str, Any] | None) -> str | None:
    """Why an executed experiment cannot be analysed (None when it can)."""
    if run.get("source") == "legacy":
        return "Imported from execution_report.json, which does not store the experiment configuration."
    if config is None:
        return "Experiment configuration not found in the run."
    if run.get("status") in ("queued", "running"):
        return ("The Resilience Test Executor is still running this plan. Analysis can start "
                "once execution and the final cleanup verification have finished.")
    return None


def _summary(store: Store, run: dict[str, Any], result: dict[str, Any],
             analysis_running: frozenset[str] | set[str] = frozenset()) -> ExperimentSummary:
    eid = result.get("experiment_id", "")
    ra = result.get("resilience_assessment") or {}
    metrics = result.get("metrics") or {}
    raw_config = store.experiment_config(run, eid)
    ineligible = _ineligible_reason(run, raw_config)
    config = raw_config or {}
    rca = _rca_for(store, run, eid)
    return ExperimentSummary(
        id=record_id(run["run_id"], eid),
        run_id=run["run_id"],
        run_name=run.get("name"),
        source="legacy" if run.get("source") == "legacy" else "dashboard",
        experiment_id=eid,
        target_service=result.get("target_service", ""),
        fault_type=result.get("fault_type", ""),
        duration_seconds=config.get("duration_seconds"),
        actual_duration_seconds=result.get("actual_duration_seconds"),
        overall_score=ra.get("overall_score"),
        classification=ra.get("classification"),
        health_status=result.get("status"),
        inject_ok=result.get("inject_ok"),
        cleanup_ok=result.get("cleanup_ok"),
        recovery_time_seconds=metrics.get("recovery_time_seconds"),
        started_at=result.get("started_at") or None,
        finished_at=result.get("finished_at") or None,
        rca_status=(rca or {}).get("status", "missing"),
        rca_validation_status=(rca or {}).get("validation_status"),
        analysis_status=_analysis_status(rca, record_id(run["run_id"], eid) in analysis_running),
        evidence_saved=bool((run.get("evidence") or {}).get(eid)),
        analysis_eligible=ineligible is None,
        analysis_ineligible_reason=ineligible,
    )


def _all_summaries(store: Store,
                   analysis_running: frozenset[str] | set[str] = frozenset()) -> list[ExperimentSummary]:
    rows = [_summary(store, run, res, analysis_running) for run, res in store.iter_records()]
    return sorted(rows, key=lambda r: r.started_at or "", reverse=True)


def _section(markdown: str, heading: str) -> str | None:
    m = re.search(rf"^##\s*{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)", markdown, re.M | re.S)
    return m.group(1).strip() if m else None


def _present_sections(markdown: str) -> list[str]:
    return [s for s in REQUIRED_SECTIONS if s not in missing_sections(markdown)]


def _run_view(run: dict[str, Any]) -> dict[str, Any]:
    return {k: run.get(k) for k in (
        "run_id", "source", "name", "status", "plan_id", "created_at", "started_at",
        "finished_at", "overall_status", "error",
    )}


# ── App factory ──────────────────────────────────────────────

def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    store = Store(settings)
    jobs = JobManager(settings, store)

    if Path.cwd().resolve() != settings.project_root:
        logger.warning(
            "Server started outside the project root (%s). The executor's analyzer writes "
            "RCA files to ./reports relative to the working directory.", settings.project_root,
        )
    stopped_batches = store.mark_interrupted_batches()
    if stopped_batches:
        logger.warning("Marked %d unfinished analysis batch(es) as interrupted", stopped_batches)
    interrupted = store.mark_interrupted_runs()
    if interrupted:
        logger.warning("Marked %d unfinished run(s) from a previous process as interrupted", interrupted)
    orphaned = jobs.reconcile_plans()
    if orphaned:
        logger.warning("Marked %d plan(s) left 'generating' by a previous process as failed: %s",
                       len(orphaned), ", ".join(orphaned))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        # Daemon job threads die with the process without running the executor's
        # finally-cleanup; sweep Toxiproxy if an execution is still in flight.
        try:
            jobs.emergency_cleanup()
        except Exception:  # never block shutdown
            logger.exception("Shutdown Toxiproxy sweep failed; verify the Toxiproxy state manually")

    app = FastAPI(title="StackTester Control Plane", version=VERSION, lifespan=lifespan,
                  description="Dashboard API over the StackTester planner, executor and analyzer.")
    app.add_middleware(
        CORSMiddleware, allow_origins=settings.cors_origins, allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE"], allow_headers=["Content-Type"],
    )
    app.state.settings, app.state.store, app.state.jobs = settings, store, jobs
    api = APIRouter(prefix="/api")

    # ── meta ─────────────────────────────────────────────────
    @api.get("/health")
    def control_plane_health() -> dict[str, Any]:
        return {"status": "ok", "version": VERSION, "time": utc_now()}

    @api.get("/settings")
    def get_settings() -> dict[str, Any]:
        analyzer = analyzer_settings_view()   # live runtime config; never includes the key
        return {
            "project_root": str(settings.project_root),
            "data_dir": str(settings.data_dir),
            "reports_dir": str(settings.reports_dir),
            "compose_file": str(settings.compose_file),
            "compose_file_exists": settings.compose_file.exists(),
            "api_base_url": settings.api_base_url,
            "healthcheck_url": settings.healthcheck_url,
            "proxy_api_map": settings.proxy_api_map,
            "openai_api_key_configured": settings.openai_key_configured,
            "planner_model": "gpt-4o-mini",
            "analyzer_model": analyzer["model"],
            "analyzer": analyzer,
            "max_duration_seconds": settings.max_duration_seconds,
            "max_compose_kb": settings.max_compose_bytes // 1024,
            "cors_origins": settings.cors_origins,
            "compose_project": settings.compose_project,
            "version": VERSION,
            "cooldown_seconds": settings.cooldown_seconds,
            "recovery_window_seconds": settings.recovery_window_seconds,
            "preflight_timeout_seconds": settings.preflight_timeout_seconds,
            "bandwidth_probe_payload_bytes": settings.bandwidth_probe_payload_bytes,
        }

    @api.get("/catalog")
    def catalog() -> dict[str, Any]:
        fields = ResilienceTest.model_fields
        return {
            "targets": [
                {"name": t, "toxiproxy_api": url, "probe_endpoint": PROBE_ENDPOINTS.get(t)}
                for t, url in settings.proxy_api_map.items()
            ],
            "fault_types": [
                {
                    "name": ft.value,
                    "parameters": [
                        {"name": p, "description": fields[p].description or "",
                         "required": p not in OPTIONAL_PARAMETERS}
                        for p in FAULT_PARAMETERS[ft.value]
                    ],
                }
                for ft in FaultType
            ],
            "max_duration_seconds": settings.max_duration_seconds,
            "execution_stages": EXECUTION_STAGES,
            "rca_sections": REQUIRED_SECTIONS,
        }

    # ── dashboard ────────────────────────────────────────────
    @api.get("/dashboard/health")
    async def dashboard_health() -> dict[str, Any]:
        return await health_snapshot(settings)

    @api.get("/dashboard/summary")
    def dashboard_summary() -> dict[str, Any]:
        rows = _all_summaries(store, _analysis_running())
        scored = [r for r in rows if r.overall_score is not None]
        counts: dict[str, int] = {}
        for r in rows:
            key = r.classification or "UNASSESSED"
            counts[key] = counts.get(key, 0) + 1
        trend = [
            {"id": r.id, "experiment_id": r.experiment_id, "timestamp": r.started_at,
             "score": r.overall_score, "classification": r.classification,
             "target_service": r.target_service, "fault_type": r.fault_type}
            for r in sorted(scored, key=lambda r: r.started_at or "")
        ]
        findings = []
        for r in rows:
            got = store.get_record(r.id)
            if not got:
                continue
            rca = _rca_for(store, got[0], r.experiment_id)
            if rca and rca.get("status") == "completed":
                summary = _section(rca["rca_markdown"], "1. Executive Summary")
                findings.append({
                    "id": r.id, "experiment_id": r.experiment_id, "report_id": rca["report_id"],
                    "classification": r.classification, "generated_at": rca.get("generated_at"),
                    "executive_summary": (summary or "")[:600] or None,
                })
            if len(findings) >= 4:
                break
        return {
            "total_experiments": len(rows),
            "scored_experiments": len(scored),
            "average_score": round(sum(r.overall_score for r in scored) / len(scored), 2) if scored else None,
            "classification_counts": counts,
            "resilient": counts.get("RESILIENT", 0),
            "partially_resilient": counts.get("PARTIALLY_RESILIENT", 0),
            "non_resilient": counts.get("NON_RESILIENT", 0),
            "trend": trend,
            "recent_experiments": [r.model_dump() for r in rows[:8]],
            "latest_findings": findings,
            "activity": store.recent_activity(15),
            "active_execution": jobs.execution_running(),
        }

    # ── planner ──────────────────────────────────────────────
    @api.get("/planner/project-compose")
    def project_compose() -> dict[str, Any]:
        if not settings.compose_file.exists():
            raise HTTPException(404, "docker-compose.yml not found in the project root.")
        return {"filename": settings.compose_file.name,
                "compose_yaml": settings.compose_file.read_text(encoding="utf-8")}

    @api.post("/planner/parse")
    def planner_parse(body: ComposeInput) -> dict[str, Any]:
        return parse_infrastructure(validate_compose(body.compose_yaml, settings))

    @api.post("/planner/analyze")
    def planner_analyze(body: ComposeInput) -> dict[str, Any]:
        raw = validate_compose(body.compose_yaml, settings)
        infra = parse_infrastructure(raw)
        plan_id = new_id("plan")
        # Register the job first: a 'generating' plan always has an owning job.
        job = jobs.register_planner(plan_id)
        now = utc_now()
        plan = {
            "plan_id": plan_id, "source": "planner", "status": "generating",
            "filename": body.filename or "docker-compose.yml",
            "created_at": now, "updated_at": now,
            "approved_at": None, "run_ids": [], "error": None, "test_plan": None,
            "generation_job_id": job["job_id"], "generation_started_at": now,
            "compose_yaml": raw, **infra,
        }
        try:
            store.save_plan(plan)
        except Exception:
            jobs.abandon_planner(job["job_id"], "Could not save the new plan.")
            raise
        job = jobs.launch_planner(job["job_id"], raw)
        return {"plan": plan, "job": job}

    def _plan_id_or_400(plan_id: str) -> str:
        if not is_safe_id(plan_id):
            raise HTTPException(400, "Invalid plan ID.")
        return plan_id

    @api.get("/plans")
    def list_plans() -> list[dict[str, Any]]:
        jobs.reconcile_plans()
        return [{k: p.get(k) for k in ("plan_id", "status", "filename", "created_at", "approved_at",
                                       "run_ids", "error", "updated_at")}
                | {"total_experiments": len(((p.get("test_plan") or {}).get("experiments")) or []),
                   "generation_active": p.get("status") == "generating"
                   and jobs.planner_job_active(p.get("generation_job_id"))}
                for p in store.list_plans()]

    @api.post("/plans/{plan_id}/cancel")
    def cancel_plan(plan_id: str) -> dict[str, Any]:
        _plan_id_or_400(plan_id)
        plan, applied = store.transition_plan(
            plan_id, {"generating"}, status="cancelled", error="Plan generation was cancelled.",
            cancelled_at=utc_now(), updated_at=utc_now())
        if plan is None:
            raise HTTPException(404, "Plan not found.")
        if not applied:
            raise HTTPException(
                409, f"Only a generating plan can be cancelled; this plan is '{plan.get('status')}'.")
        stopped = jobs.cancel_planner(plan.get("generation_job_id"))
        removed = store.remove_plan_temp_files(plan_id)
        store.log_activity("planner", "cancel_plan", "completed",
                           "generation stopped" if stopped else "no active generation job",
                           {"plan_id": plan_id})
        return {**plan, "job_stopped": stopped, "removed_temp_files": removed}

    @api.delete("/plans/{plan_id}")
    def delete_plan(plan_id: str) -> dict[str, Any]:
        _plan_id_or_400(plan_id)
        jobs.reconcile_plans()  # an orphaned 'generating' plan becomes deletable

        def guard(plan: dict[str, Any]) -> None:
            if plan.get("status") == "generating":
                raise HTTPException(409, "This plan is still generating. Cancel the generation first.")
            running = jobs.execution_running()
            run = store.get_run(running["job_id"]) if running else None
            if run and run.get("plan_id") == plan_id:
                raise HTTPException(409, "An execution of this plan is in progress; wait for it to finish.")

        deleted = store.delete_plan(plan_id, guard=guard)
        if deleted is None:
            raise HTTPException(404, "Plan not found (it may already have been deleted).")
        store.log_activity("planner", "delete_plan", "completed", ref={"plan_id": plan_id})
        return {**deleted, "deleted": True}

    @api.get("/plans/{plan_id}")
    def get_plan(plan_id: str) -> dict[str, Any]:
        jobs.reconcile_plans()
        plan = store.get_plan(plan_id)
        if plan is None:
            raise HTTPException(404, "Plan not found.")
        # Deterministic consistency check, computed on read; the stored plan is unchanged.
        cp = plan.get("test_plan")
        return {**plan, "review_warnings": review_plan(cp) if isinstance(cp, dict) else []}

    @api.post("/plans/{plan_id}/approve")
    def approve_plan(plan_id: str) -> dict[str, Any]:
        plan = store.get_plan(plan_id)
        if plan is None:
            raise HTTPException(404, "Plan not found.")
        if not plan.get("test_plan"):
            raise HTTPException(409, "The plan has not been generated yet.")
        validate_plan_for_execution(plan["test_plan"], settings)
        updated = store.update_plan(plan_id, status="approved", approved_at=utc_now())
        store.log_activity("planner", "approve_plan", "completed", ref={"plan_id": plan_id})
        return updated or plan

    @api.post("/plans/{plan_id}/execute", response_model=JobView)
    def execute_plan(plan_id: str) -> dict[str, Any]:
        plan = store.get_plan(plan_id)
        if plan is None:
            raise HTTPException(404, "Plan not found.")
        if plan.get("status") not in ("approved", "executed"):
            raise HTTPException(409, "Approve the plan before executing it.")
        model = validate_plan_for_execution(plan["test_plan"], settings)
        job = _start_run(model, name=f"Planner plan {plan_id}", plan_id=plan_id)
        store.update_plan(plan_id, status="executed", run_ids=[*plan.get("run_ids", []), job["job_id"]])
        return job

    # ── experiments ──────────────────────────────────────────
    def _start_run(model: ResilienceTestPlan, name: str, plan_id: str | None) -> dict[str, Any]:
        running = jobs.execution_running()
        if running:
            raise HTTPException(409, f"Run {running['job_id']} is still in progress; wait for it to finish.")
        run_id = new_id("run")
        run = {
            "run_id": run_id, "source": "dashboard", "name": name, "plan_id": plan_id,
            "status": "queued", "created_at": utc_now(), "started_at": None, "finished_at": None,
            "plan": model.model_dump(mode="json"), "results": [], "evidence": {}, "analyses": {},
            "report": None, "overall_status": None, "error": None, "logs": [],
        }
        store.save_run(run)
        try:
            return jobs.start_execution(run)
        except RuntimeError as exc:
            store.mutate_run(run_id, lambda r: r.update(status="failed", error=str(exc)))
            raise HTTPException(409, str(exc)) from exc

    @api.post("/experiments", response_model=JobView)
    def create_experiment(body: ExperimentCreate) -> dict[str, Any]:
        if body.target_service not in settings.proxy_api_map:
            raise HTTPException(422, f"Unsupported target '{body.target_service}'.")
        if body.duration_seconds > settings.max_duration_seconds:
            raise HTTPException(422, f"Duration must be at most {settings.max_duration_seconds}s.")
        slug = re.sub(r"[^a-z0-9]+", "-", body.name.lower()).strip("-")[:40] or "experiment"
        experiment_id = f"{slug}-{new_id('x').rsplit('-', 1)[1]}"
        params = {p: getattr(body, p) for ps in FAULT_PARAMETERS.values() for p in ps}
        exp = ResilienceTest(
            experiment_id=experiment_id,
            target_service=body.target_service,
            fault_type=body.fault_type,
            duration_seconds=body.duration_seconds,
            rationale=body.rationale or f"Manual {body.fault_type.value} experiment on {body.target_service}.",
            expected_impact=body.expected_impact or "Not specified.",
            risk_level=body.risk_level,
            rollback=("Re-enable the Toxiproxy proxy." if body.fault_type == FaultType.PARTITION
                      else "Remove the injected Toxiproxy toxic."),
            **params,
        )
        plan = ResilienceTestPlan(summary=body.name, total_experiments=1, experiments=[exp],
                         execution_order=[experiment_id])
        validate_plan_for_execution(plan.model_dump(mode="json"), settings)
        return _start_run(plan, name=body.name, plan_id=None)

    def _analysis_running() -> set[str]:
        return jobs.analysing_record_ids()

    @api.get("/experiments", response_model=list[ExperimentSummary])
    def list_experiments() -> list[ExperimentSummary]:
        return _all_summaries(store, _analysis_running())

    @api.get("/experiments/{rid}", response_model=ExperimentDetail)
    def get_experiment(rid: str) -> ExperimentDetail:
        got = store.get_record(rid)
        if got is None:
            raise HTTPException(404, "Experiment not found.")
        run, result = got
        eid = result["experiment_id"]
        config = store.experiment_config(run, eid)
        rca = _rca_for(store, run, eid)
        active = jobs.active_analysis(rid)
        waiting_in = jobs.queued_in_batch(rid)
        reason = _ineligible_reason(run, config)
        if reason and run.get("source") != "legacy" and config is not None:
            reason = reason if active is None else "Analysis is already running."
        if reason is None:
            if active is not None:
                reason = "Analysis is already running."
            elif waiting_in:
                reason = f"Waiting for its turn in multi-experiment analysis {waiting_in}."
            elif rca and rca.get("status") == "completed":
                reason = "An RCA report already exists for this experiment."
        summary = _summary(store, run, result, {rid} if active else frozenset())
        return ExperimentDetail(
            summary=summary, configuration=config, result=result,
            rca=rca, run=_run_view(run), can_analyze=reason is None, analyze_unavailable_reason=reason,
            analysis_status=summary.analysis_status, analysis_job=active,
            evidence=saved_evidence_overview((run.get("evidence") or {}).get(eid)),
        )

    @api.post("/experiments/{rid}/analysis/revalidate", response_model=RevalidationResult)
    def revalidate_report(rid: str) -> RevalidationResult:
        """Re-validate the stored RCA report with the current deterministic validator.

        Only the report's validation metadata changes (the replaced result is kept in
        ``validation_history``). The RCA text, the experiment result, metrics, scores,
        classification, evidence and the Analyzer's generation metadata are untouched.
        No LLM call, no Docker access, nothing is executed.
        """
        from stacktester.analyzer import revalidate_report as run_validator

        got = store.get_record(rid)
        if got is None:
            raise HTTPException(404, "Experiment not found.")
        run, result = got
        eid = result.get("experiment_id")
        if run.get("source") == "legacy":
            raise HTTPException(422, "Reports imported from execution_report.json / reports/*.md have no "
                                     "stored experiment configuration or evidence and cannot be re-validated.")
        if jobs.active_analysis(rid) is not None or jobs.queued_in_batch(rid):
            raise HTTPException(409, "An analysis of this experiment is running; re-validate after it finishes.")
        report = (run.get("analyses") or {}).get(eid)
        if not report:
            raise HTTPException(404, "No RCA report exists for this experiment.")
        if report.get("status") != "completed" or not (report.get("rca_markdown") or "").strip():
            raise HTTPException(422, "The stored analysis is not a completed RCA report "
                                     f"(status: {report.get('status') or 'unknown'}); there is nothing to re-validate.")
        config = store.experiment_config(run, eid)
        if config is None:
            raise HTTPException(422, "The experiment configuration is missing from the run.")
        if not result.get("resilience_assessment") or result.get("metrics") is None:
            raise HTTPException(422, "The stored experiment result has no metrics or resilience assessment; "
                                     "the report cannot be validated against it.")
        saved_logs = (run.get("evidence") or {}).get(eid)
        if not saved_logs:
            raise HTTPException(422, "No saved evidence for this experiment: it was executed before service logs "
                                     "were saved with the run. Validating without its logs could produce "
                                     "incorrect findings, so the stored validation was left unchanged.")
        fingerprint = (report.get("generated_at"), report.get("report_path"), report.get("rca_markdown"))
        try:
            validation = run_validator(ResilienceTest(**config), result, report, saved_logs)
        except Exception as exc:  # noqa: BLE001 — never store a result that did not complete
            logger.exception("re-validation of %s failed", rid)
            raise HTTPException(500, f"Validation could not complete ({type(exc).__name__}: {exc}); "
                                     "the stored validation was not changed.") from exc
        revalidated_at = utc_now()
        previous: dict[str, Any] = {}

        class _ReportChanged(Exception):
            pass

        def apply(r: dict[str, Any]) -> None:
            # Under the store lock: re-read the current record so concurrent requests
            # each append the result they actually replace (no lost history).
            current = (r.get("analyses") or {}).get(eid)
            if not current or (current.get("generated_at"), current.get("report_path"),
                               current.get("rca_markdown")) != fingerprint:
                raise _ReportChanged
            old = current.get("validation")
            previous["value"] = old
            history = list(current.get("validation_history") or [])
            history.append({**old, "replaced_at": revalidated_at} if old else {
                "status": None, "validator_version": None, "validated_at": None,
                "note": "Not validated: the report was generated before RCA validation existed.",
                "replaced_at": revalidated_at})
            current["validation_history"] = history
            current["validation"] = {**validation, "revalidated": True}
            current["validation_status"] = validation["status"]
            current["revalidated_at"] = revalidated_at

        try:
            updated = store.mutate_run(run["run_id"], apply)
        except _ReportChanged:
            raise HTTPException(409, "The report changed while it was being re-validated; try again.") from None
        except Exception as exc:  # noqa: BLE001 — the atomic write leaves the stored run unchanged
            logger.exception("saving re-validation of %s failed", rid)
            raise HTTPException(500, f"The new validation result could not be saved ({type(exc).__name__}); "
                                     "the stored validation was not changed.") from exc
        if updated is None:
            raise HTTPException(404, "Experiment not found.")
        stored = updated["analyses"][eid]
        store.log_activity("analyzer", "revalidate_rca", validation["status"], eid,
                           {"run_id": run["run_id"], "experiment_id": eid,
                            "validator_version": validation["validator_version"],
                            "previous_status": (previous.get("value") or {}).get("status")})
        return RevalidationResult(
            experiment_record_id=rid, experiment_id=eid, report_id=rid,
            validation_status=validation["status"], validator_version=validation["validator_version"],
            revalidated_at=revalidated_at, validation=stored["validation"],
            previous_validation=previous.get("value"), validation_history=stored["validation_history"])

    @api.get("/experiments/{rid}/analysis", response_model=AnalysisStatusView)
    def analysis_status(rid: str) -> AnalysisStatusView:
        """Lightweight status/result view for the Resilience Analysis Agent page."""
        d = get_experiment(rid)
        return AnalysisStatusView(
            experiment_record_id=rid, analysis_status=d.analysis_status, job=d.analysis_job,
            can_analyze=d.can_analyze, analyze_unavailable_reason=d.analyze_unavailable_reason,
            evidence=d.evidence, rca=d.rca,
        )

    @api.post("/experiments/{rid}/analyze", response_model=JobView)
    def analyze(rid: str) -> dict[str, Any]:
        """Explicitly start (or retry after failure) the Resilience Analysis Agent.

        Uses the experiment's saved result and evidence only: no experiment is run and
        no fault is injected. 409 when an analysis is already running or an RCA exists.
        """
        detail = get_experiment(rid)
        if not detail.can_analyze:
            raise HTTPException(409, detail.analyze_unavailable_reason or "Analysis not possible.")
        try:
            return jobs.start_analysis(rid, detail.summary.run_id, detail.summary.experiment_id)
        except AnalysisInProgress as exc:
            raise HTTPException(409, str(exc)) from exc

    # ── multi-experiment analysis (same agent, sequential) ───
    def _batch_view(batch: dict[str, Any], include_report: bool = True) -> BatchView:
        items = []
        running = jobs.analysing_record_ids()
        for item in batch.get("experiments") or []:
            live = None
            got = store.get_record(item["record_id"])
            if got:
                live = _analysis_status(_rca_for(store, got[0], item["experiment_id"]),
                                        item["record_id"] in running)
            items.append({**item, "analysis_status": live})
        statuses = [i.get("status") for i in items]
        cons = dict(batch.get("consolidated") or {}) or None
        if cons is not None:
            if cons.get("status") == "completed":
                cons["report_id"] = CONSOLIDATED_REPORT_PREFIX + batch["batch_id"]
            if not include_report:
                cons.pop("rca_markdown", None)
                cons.pop("raw_llm_output", None)
        job = jobs.get(batch["job_id"]) if batch.get("job_id") else None
        if job is not None:
            job.pop("logs", None)
        return BatchView(**{
            **{k: v for k, v in batch.items() if k not in ("experiments", "consolidated", "progress")},
            "experiments": items,
            "consolidated": cons,
            "job": job if job and job["status"] in ("queued", "running") else None,
            "progress": {
                "total": len(items),
                "completed": sum(s in ("completed", "reused") for s in statuses),
                "failed": sum(s == "failed" for s in statuses),
                "running": sum(s == "running" for s in statuses),
                "pending": sum(s == "pending" for s in statuses),
            },
            "can_retry": batch.get("status") in ("partially_failed", "failed", "interrupted"),
        })

    def _get_batch_or_404(batch_id: str) -> dict[str, Any]:
        batch = store.get_batch(batch_id)
        if batch is None:
            raise HTTPException(404, "Analysis batch not found.")
        return batch

    def _batch_running() -> dict[str, Any] | None:
        return next((b for b in store.list_batches() if b.get("status") in ("queued", "running")), None)

    def _start_or_409(batch: dict[str, Any], discard_on_conflict: bool) -> None:
        try:
            jobs.start_batch(batch)
        except AnalysisInProgress as exc:
            if discard_on_conflict:
                store.discard_batch(batch["batch_id"])
            raise HTTPException(409, str(exc)) from exc

    @api.get("/analysis-batches", response_model=list[BatchView])
    def list_batches() -> list[BatchView]:
        return [_batch_view(b, include_report=False) for b in store.list_batches()]

    @api.get("/analysis-batches/{batch_id}", response_model=BatchView)
    def get_batch(batch_id: str) -> BatchView:
        return _batch_view(_get_batch_or_404(batch_id))

    @api.post("/analysis-batches", response_model=BatchView)
    def create_batch(body: BatchCreate) -> BatchView:
        """Explicitly analyse up to five experiments one after the other, then consolidate.

        Experiments that already have a completed RCA are reused unless listed in
        ``regenerate_ids``. Nothing is executed and no fault is injected.
        """
        active = _batch_running()
        if active:
            raise HTTPException(409, f"Multi-experiment analysis {active['batch_id']} is still running; "
                                     "wait for it to finish.")
        experiments = []
        for rid in body.record_ids:
            got = store.get_record(rid)
            if got is None:
                raise HTTPException(404, f"Experiment {rid} not found.")
            run, result = got
            eid = result["experiment_id"]
            reason = _ineligible_reason(run, store.experiment_config(run, eid))
            if reason:
                raise HTTPException(422, f"{eid}: {reason}")
            ra = result.get("resilience_assessment") or {}
            rca = _rca_for(store, run, eid)
            item = {
                "record_id": rid, "run_id": run["run_id"], "experiment_id": eid,
                "target_service": result.get("target_service"), "fault_type": result.get("fault_type"),
                "overall_score": ra.get("overall_score"), "classification": ra.get("classification"),
                "executed_at": result.get("started_at") or None,
                "mode": "analyse", "status": "pending", "stage": None, "error": None,
                "report_id": None, "report_path": None, "validation_status": None,
                "generated_at": None, "started_at": None, "finished_at": None,
            }
            if rca and rca.get("status") == "completed":
                if rid in body.regenerate_ids:
                    item["mode"] = "regenerate"
                else:   # reuse the existing report; never regenerate automatically
                    item.update(mode="reuse", status="reused", report_id=rca.get("report_id"),
                                report_path=rca.get("report_path"),
                                validation_status=rca.get("validation_status"),
                                generated_at=rca.get("generated_at"))
            experiments.append(item)
        batch_id = new_id("batch")
        batch = {
            "batch_id": batch_id, "status": "queued", "created_at": utc_now(), "started_at": None,
            "finished_at": None, "attempts": 0, "job_id": None, "stage": None, "message": None,
            "current_record_id": None, "current_index": None, "error": None,
            "experiments": experiments, "consolidated": {"status": "not_started"},
        }
        store.save_batch(batch)
        _start_or_409(batch, discard_on_conflict=True)
        return _batch_view(store.get_batch(batch_id) or batch)

    @api.post("/analysis-batches/{batch_id}/retry", response_model=BatchView)
    def retry_batch(batch_id: str) -> BatchView:
        """Continue a batch: only failed / not-started experiments are analysed again;
        successful individual reports are kept. Then the consolidated report is generated."""
        batch = _get_batch_or_404(batch_id)
        if batch.get("status") in ("queued", "running"):
            raise HTTPException(409, "This analysis batch is still running.")
        if batch.get("status") == "completed":
            raise HTTPException(409, "This analysis batch already completed; nothing to retry.")
        active = _batch_running()
        if active:
            raise HTTPException(409, f"Multi-experiment analysis {active['batch_id']} is still running.")
        for item in batch["experiments"]:
            if item.get("status") in ("completed", "reused"):
                continue
            got = store.get_record(item["record_id"])
            if got is None:
                raise HTTPException(422, f"{item['experiment_id']}: experiment no longer exists.")
            reason = _ineligible_reason(got[0], store.experiment_config(got[0], item["experiment_id"]))
            if reason:
                raise HTTPException(422, f"{item['experiment_id']}: {reason}")

        def reset(b: dict[str, Any]) -> None:
            for item in b["experiments"]:
                if item.get("status") not in ("completed", "reused"):
                    item.update(status="pending", stage=None, error=None, finished_at=None)
            b["consolidated"] = {"status": "not_started"}
            b.update(status="queued", error=None, finished_at=None, message=None)
        batch = store.mutate_batch(batch_id, reset) or batch
        _start_or_409(batch, discard_on_conflict=False)
        return _batch_view(store.get_batch(batch_id) or batch)

    @api.get("/runs")
    def list_runs() -> list[dict[str, Any]]:
        return [_run_view(r) | {"experiments": len(r.get("results") or []),
                                "planned": len(((r.get("plan") or {}).get("execution_order")) or [])}
                for r in store.list_runs()]

    @api.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = store.get_run(run_id)
        if run is None:
            raise HTTPException(404, "Run not found.")
        return run

    # ── jobs ─────────────────────────────────────────────────
    @api.get("/jobs", response_model=list[JobView])
    def list_jobs() -> list[dict[str, Any]]:
        return jobs.list()

    @api.get("/jobs/{job_id}", response_model=JobView)
    def get_job(job_id: str) -> dict[str, Any]:
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(404, "Job not found (jobs are kept in memory until the server restarts).")
        return job

    # ── reports ──────────────────────────────────────────────
    def _report_index() -> list[ReportDetail]:
        out: list[ReportDetail] = []
        referenced: set[str] = set()
        for run in store.list_runs():
            for eid, analysis in (run.get("analyses") or {}).items():
                if analysis.get("report_path"):
                    referenced.add(str(Path(analysis["report_path"]).resolve()))
                if analysis.get("status") != "completed":
                    continue
                md = analysis.get("rca_markdown") or ""
                rid = record_id(run["run_id"], eid)
                out.append(ReportDetail(
                    report_id=rid, kind="run", title=f"StackTester Report: {eid}", experiment_id=eid,
                    experiment_record_id=rid, generated_at=analysis.get("generated_at"),
                    missing_sections=missing_sections(md), size_bytes=len(md.encode("utf-8")),
                    markdown=md, present_sections=_present_sections(md),
                ))
        for batch in store.list_batches():
            cons = batch.get("consolidated") or {}
            if cons.get("report_path"):
                referenced.add(str(Path(cons["report_path"]).resolve()))
            if cons.get("status") != "completed":
                continue
            md = cons.get("rca_markdown") or ""
            out.append(ReportDetail(
                report_id=CONSOLIDATED_REPORT_PREFIX + batch["batch_id"], kind="consolidated",
                title=f"StackTester Consolidated Resilience Analysis: {batch['batch_id']}",
                experiment_id=None, experiment_record_id=None, generated_at=cons.get("generated_at"),
                missing_sections=cons.get("missing_sections") or [], size_bytes=len(md.encode("utf-8")),
                markdown=md, present_sections=_present_sections(md),
            ))
        legacy = store.legacy_run()
        legacy_ids = {r.get("experiment_id") for r in (legacy or {}).get("results", [])}
        for path in store.report_files():
            if str(path.resolve()) in referenced:
                continue
            text = path.read_text(encoding="utf-8")
            eid = store.report_experiment_id(path.name)
            linked = record_id(LEGACY_RUN_ID, eid) if eid in legacy_ids and \
                path.name.startswith("stacktester_report_") else None
            out.append(ReportDetail(
                report_id=FILE_REPORT_PREFIX + path.name, kind="file", title=path.name, experiment_id=eid,
                experiment_record_id=linked,
                generated_at=store.report_generated_at(text, path.stat().st_mtime),
                missing_sections=missing_sections(text), size_bytes=path.stat().st_size,
                markdown=text, present_sections=_present_sections(text),
            ))
        return sorted(out, key=lambda r: r.generated_at or "", reverse=True)

    def _find_report(report_id: str) -> ReportDetail:
        if report_id.startswith(FILE_REPORT_PREFIX):
            name = report_id[len(FILE_REPORT_PREFIX):]
            if not store.report_file(name):
                raise HTTPException(404, "Report not found.")
        elif report_id.startswith(CONSOLIDATED_REPORT_PREFIX):
            if not store.get_batch(report_id[len(CONSOLIDATED_REPORT_PREFIX):]):
                raise HTTPException(404, "Report not found.")
        elif not store.get_record(report_id):
            raise HTTPException(404, "Report not found.")
        for r in _report_index():
            if r.report_id == report_id:
                return r
        raise HTTPException(404, "Report not found.")

    @api.get("/reports", response_model=list[ReportSummary])
    def list_reports() -> list[ReportSummary]:
        return [ReportSummary(**r.model_dump(exclude={"markdown", "present_sections"}))
                for r in _report_index()]

    @api.get("/reports/{report_id}", response_model=ReportDetail)
    def get_report(report_id: str) -> ReportDetail:
        return _find_report(report_id)

    @api.get("/reports/{report_id}/download", response_class=PlainTextResponse)
    def download_report(report_id: str) -> PlainTextResponse:
        r = _find_report(report_id)
        if r.kind == "run":
            body = f"# {r.title}\n_Generated: {r.generated_at}_\n\n{r.markdown}"
            filename = f"stacktester_report_{r.experiment_id}.md"
        elif r.kind == "consolidated":
            body = f"# {r.title}\n_Generated: {r.generated_at}_\n\n{r.markdown}"
            filename = f"stacktester_consolidated_{r.report_id[len(CONSOLIDATED_REPORT_PREFIX):]}.md"
        else:
            body, filename = r.markdown, r.title
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
        return PlainTextResponse(body, media_type="text/markdown; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{safe}"'})

    # ── infrastructure ───────────────────────────────────────
    @api.get("/infrastructure")
    async def infrastructure() -> dict[str, Any]:
        compose: dict[str, Any] | None = None
        compose_error = None
        if settings.compose_file.exists():
            try:
                compose = parse_infrastructure(settings.compose_file.read_text(encoding="utf-8"))
            except HTTPException as exc:
                compose_error = str(exc.detail)
        else:
            compose_error = "docker-compose.yml not found in the project root."
        return {"compose_file": str(settings.compose_file), "compose": compose,
                "compose_error": compose_error, "health": await health_snapshot(settings)}

    app.include_router(api)
    return app
