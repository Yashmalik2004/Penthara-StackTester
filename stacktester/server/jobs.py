"""Background jobs that run the existing agents off the FastAPI event loop.

* planner   → ``build_planner_graph().invoke(...)``
* execution → ``build_executor_graph().stream(...)`` (baseline → fault → recovery
              → metrics → resilience → analyzer, exactly as ``run_executor.py``)
* analysis  → ``analyzer.analyze_experiment(...)`` for an experiment whose RCA
              is missing or failed

Live progress comes from two places: LangGraph node updates (results/analyses
as each node completes) and the executor's own log lines, captured per job
thread. No resilience-test logic is re-implemented here.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable

from stacktester.server.config import Settings
from stacktester.server.store import Store, jsonable, new_id, utc_now

logger = logging.getLogger("stacktester.server.jobs")

EXECUTION_STAGES = [
    "queued", "loading_plan", "cooldown", "preflight", "baseline", "injecting_fault",
    "during_fault", "health_check", "cleanup", "recovery", "analysis",
    "verifying_cleanup", "summarizing", "completed",
]

# Ordered (pattern, stage) rules matched against executor log messages.
_STAGE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^node: load_plan"), "loading_plan"),
    (re.compile(r"^━━━ \[\d+/\d+\]"), "preflight"),
    (re.compile(r"^cooldown: waiting"), "cooldown"),
    (re.compile(r"^preflight: waiting"), "preflight"),
    (re.compile(r"^preflight: ready="), "baseline"),
    (re.compile(r"^baseline: \d+ probe"), "injecting_fault"),
    (re.compile(r"^Fault active for"), "during_fault"),
    (re.compile(r"^Skipping during-fault"), "health_check"),
    (re.compile(r"^during_fault: \d+ probe"), "health_check"),
    (re.compile(r"^Healthcheck after fault"), "cleanup"),
    (re.compile(r"^cleanup: removing fault"), "cleanup"),
    (re.compile(r"^(recovery: observing|recovery: \d+ probe|Skipping recovery)"), "recovery"),
    (re.compile(r"^node: analyze"), "analysis"),
    (re.compile(r"^node: final_cleanup"), "verifying_cleanup"),
    (re.compile(r"^node: summarize"), "summarizing"),
]
_EXP_START = re.compile(r"^━━━ \[(\d+)/(\d+)\] (\S+)")

# Fraction of one experiment completed when a stage *starts*.
_STAGE_FRACTION = {
    "preflight": 0.0, "cooldown": 0.0, "baseline": 0.06, "injecting_fault": 0.10,
    "during_fault": 0.12, "health_check": 0.57, "cleanup": 0.59, "recovery": 0.62,
    "analysis": 0.92,
}
_DURING_FAULT_SPAN = 0.45  # from 0.12 to 0.57, advanced by elapsed fault time
_RECOVERY_SPAN = 0.28      # from 0.62 to 0.90, advanced by elapsed recovery-window time


class _ThreadLogHandler(logging.Handler):
    """Forward records emitted by one thread to a callback."""

    def __init__(self, thread_id: int, sink: Callable[[logging.LogRecord, str], None]) -> None:
        super().__init__(level=logging.INFO)
        self.thread_id = thread_id
        self.sink = sink
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self.thread_id:
            return
        try:
            self.sink(record, self.format(record))
        except Exception:  # never let log capture break a job
            pass


class JobManager:
    def __init__(self, settings: Settings, store: Store) -> None:
        self.s = settings
        self.store = store
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._lock = threading.RLock()
        self._execution_lock = threading.Lock()
        logging.getLogger("stacktester").setLevel(logging.INFO)

    # ── public API ───────────────────────────────────────────
    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._view(job) if job else None

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j["created_at"], reverse=True)
            return [self._view(j, include_logs=False) for j in jobs[:limit]]

    def execution_running(self) -> dict[str, Any] | None:
        with self._lock:
            for job in self._jobs.values():
                if job["kind"] == "execution" and job["status"] in ("queued", "running"):
                    return self._view(job, include_logs=False)
        return None

    def start_planner(self, plan_id: str, compose_raw: str) -> dict[str, Any]:
        job = self.register_planner(plan_id)
        return self.launch_planner(job["job_id"], compose_raw)

    def register_planner(self, plan_id: str) -> dict[str, Any]:
        """Register a planner job *before* its plan is persisted as 'generating', so
        reconciliation can never see a generating plan without its owning job."""
        job = self._new_job("planner", {"plan_id": plan_id})
        with self._lock:
            self._cancel_events[job["job_id"]] = threading.Event()
        return self._view(job)

    def launch_planner(self, job_id: str, compose_raw: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs[job_id]
        self._spawn(job, self._run_planner, job["ref"]["plan_id"], compose_raw)
        return self._view(job)

    def abandon_planner(self, job_id: str, error: str) -> None:
        """Mark a registered planner job that was never launched as failed."""
        with self._lock:
            job = self._jobs.get(job_id)
        if job is not None and job["status"] == "queued":
            self._update(job, status="failed", error=error, finished_at=utc_now())

    def planner_job_active(self, job_id: str | None) -> bool:
        if not job_id:
            return False
        with self._lock:
            job = self._jobs.get(job_id)
            return bool(job and job["kind"] == "planner" and job["status"] in ("queued", "running"))

    def cancel_planner(self, job_id: str | None) -> bool:
        """Signal a planner job to stop. Returns False if it is not active."""
        with self._lock:
            event = self._cancel_events.get(job_id or "")
            active = self.planner_job_active(job_id)
        if event is None or not active:
            return False
        event.set()
        return True

    def reconcile_plans(self) -> list[str]:
        """Mark plans stuck in 'generating' whose generation job is not active.

        Decided by actual job state, not elapsed time: planner jobs live in this
        process, so a 'generating' plan is genuinely active only while the job
        recorded in its ``generation_job_id`` is queued or running here. A plan
        from a previous server process, or whose job ended without persisting a
        result, is marked 'failed' (compare-and-set, so a concurrent completion
        or cancellation wins) and only its own temporary files are removed.
        """
        reconciled = []
        for plan in self.store.list_plans():
            if plan.get("status") != "generating":
                continue
            job_id = plan.get("generation_job_id")
            if self.planner_job_active(job_id):
                continue
            with self._lock:
                job = self._jobs.get(job_id or "")
                job_status, job_error = (job["status"], job["error"]) if job else (None, None)
            since = plan.get("generation_started_at") or plan.get("created_at") or "unknown time"
            if job is None:
                reason = ("Plan generation was interrupted: no active Resilience Planning Agent job owns this "
                          f"plan (generation started {since}; the control-plane server was "
                          "restarted or stopped before it finished).")
            elif job_status == "failed":
                reason = f"Plan generation failed: {job_error or 'unknown error'}"
            else:
                reason = (f"Plan generation ended ({job_status}) without saving a result "
                          f"(started {since}).")
            _, applied = self.store.transition_plan(
                plan["plan_id"], {"generating"}, status="failed", error=reason,
                failure_reason="orphaned_generation", updated_at=utc_now())
            if applied:
                self.store.remove_plan_temp_files(plan["plan_id"])
                self.store.log_activity("planner", "generate_plan", "failed", reason,
                                        {"plan_id": plan["plan_id"]})
                reconciled.append(plan["plan_id"])
        return reconciled

    def start_execution(self, run: dict[str, Any]) -> dict[str, Any]:
        """Start an executor run. Raises RuntimeError if one is already active."""
        if not self._execution_lock.acquire(blocking=False):
            raise RuntimeError("Another experiment run is already in progress.")
        try:
            plan = run["plan"]
            job = self._new_job("execution", {"run_id": run["run_id"]}, job_id=run["run_id"])
            job["total_experiments"] = len(plan.get("execution_order") or [])
            job["durations"] = {
                e["experiment_id"]: float(e.get("duration_seconds") or 0)
                for e in plan.get("experiments") or []
            }
            self._spawn(job, self._run_execution, run["run_id"])
            return self._view(job)
        except Exception:
            self._execution_lock.release()
            raise

    def start_analysis(self, rid: str, run_id: str, experiment_id: str) -> dict[str, Any]:
        job = self._new_job("analysis", {"record_id": rid, "run_id": run_id,
                                         "experiment_id": experiment_id})
        self._spawn(job, self._run_analysis, run_id, experiment_id)
        return self._view(job)

    # ── job bookkeeping ──────────────────────────────────────
    def _new_job(self, kind: str, ref: dict[str, Any], job_id: str | None = None) -> dict[str, Any]:
        job = {
            "job_id": job_id or new_id(kind),
            "kind": kind,
            "status": "queued",
            "stage": "queued",
            "stage_started_at": time.time(),
            "ref": ref,
            "created_at": utc_now(),
            "started_at": None,
            "finished_at": None,
            "error": None,
            "logs": [],
            "completed_experiments": 0,
            "total_experiments": 0,
            "current_experiment": None,
            "durations": {},
        }
        with self._lock:
            self._jobs[job["job_id"]] = job
        return job

    def _update(self, job: dict[str, Any], **changes: Any) -> None:
        with self._lock:
            if "stage" in changes and changes["stage"] != job.get("stage"):
                job["stage_started_at"] = time.time()
            job.update(changes)

    def _append_log(self, job: dict[str, Any], line: str) -> None:
        with self._lock:
            job["logs"].append(line)
            overflow = len(job["logs"]) - self.s.max_log_lines
            if overflow > 0:
                del job["logs"][:overflow]

    def _spawn(self, job: dict[str, Any], target: Callable[..., None], *args: Any) -> None:
        def runner() -> None:
            handler = _ThreadLogHandler(threading.get_ident(), self._make_sink(job))
            root = logging.getLogger("stacktester")
            root.addHandler(handler)
            self._update(job, status="running", started_at=utc_now())
            try:
                target(job, *args)
                if job["status"] == "running":
                    self._update(job, status="completed", stage="completed")
            except Exception as exc:  # surfaced to the UI, never raised into the server
                logger.exception("job %s failed", job["job_id"])
                self._update(job, status="failed", error=f"{type(exc).__name__}: {exc}")
            finally:
                root.removeHandler(handler)
                self._update(job, finished_at=utc_now())
                if job["kind"] == "execution":
                    self._execution_lock.release()

        threading.Thread(target=runner, name=f"job-{job['job_id']}", daemon=True).start()

    def _make_sink(self, job: dict[str, Any]) -> Callable[[logging.LogRecord, str], None]:
        def sink(record: logging.LogRecord, line: str) -> None:
            self._append_log(job, line)
            if job["kind"] != "execution":
                return
            message = record.getMessage()
            m = _EXP_START.match(message)
            if m:
                self._update(job, current_experiment=m.group(3),
                             completed_experiments=int(m.group(1)) - 1)
            for pattern, stage in _STAGE_RULES:
                if pattern.match(message):
                    self._update(job, stage=stage)
                    break
        return sink

    def _view(self, job: dict[str, Any], include_logs: bool = True) -> dict[str, Any]:
        view = {k: v for k, v in job.items() if k not in ("logs", "durations", "stage_started_at")}
        view["progress"] = self._progress(job)
        view["log_count"] = len(job["logs"])
        if include_logs:
            view["logs"] = list(job["logs"][-500:])
        if job["kind"] == "execution":
            view["stages"] = EXECUTION_STAGES
        return view

    @staticmethod
    def _progress(job: dict[str, Any]) -> float:
        if job["status"] == "completed":
            return 1.0
        if job["kind"] != "execution":
            return 0.0 if job["status"] == "queued" else 0.5
        total = job.get("total_experiments") or 0
        if total <= 0:
            return 0.0
        stage = job.get("stage")
        if stage in ("verifying_cleanup", "summarizing"):
            return 0.98
        frac = _STAGE_FRACTION.get(stage or "", 0.0)
        elapsed = time.time() - job["stage_started_at"]
        if stage == "during_fault":
            duration = job["durations"].get(job.get("current_experiment") or "", 0.0)
            if duration > 0:
                frac += _DURING_FAULT_SPAN * min(1.0, elapsed / duration)
        elif stage == "recovery":
            window = job.get("recovery_window_seconds") or 0.0
            if window > 0:
                frac += _RECOVERY_SPAN * min(1.0, elapsed / window)
        done = job.get("completed_experiments") or 0
        return round(min(0.99, (done + frac) / total), 3)

    # ── workers ──────────────────────────────────────────────
    def _run_planner(self, job: dict[str, Any], plan_id: str, compose_raw: str) -> None:
        from stacktester.planner import build_planner_graph

        job_id = job["job_id"]
        cancel = self._cancel_events.setdefault(job_id, threading.Event())
        self._update(job, stage="generating_plan")
        self.store.log_activity("planner", "generate_plan", "started", ref={"plan_id": plan_id})

        # The planner graph (one blocking LLM call) runs in a worker thread so this
        # job can stop as soon as cancellation is requested. A worker abandoned by a
        # cancel can never persist anything: every write below is a compare-and-set
        # on status == 'generating' and this job's id.
        box: dict[str, Any] = {}
        done = threading.Event()
        sink = self._make_sink(job)

        def work() -> None:
            handler = _ThreadLogHandler(threading.get_ident(), sink)
            logging.getLogger("stacktester").addHandler(handler)
            try:
                box["result"] = build_planner_graph().invoke({"compose_raw": compose_raw})
            except BaseException as exc:  # noqa: BLE001 - reported through the job
                box["error"] = exc
            finally:
                logging.getLogger("stacktester").removeHandler(handler)
                done.set()

        threading.Thread(target=work, name=f"planner-{job_id}", daemon=True).start()
        while not done.wait(0.05):
            if cancel.is_set():
                break
        if cancel.is_set():
            self._finish_cancelled(job, plan_id)
            return

        try:
            if "error" in box:
                raise box["error"]
            result = box["result"]
            if result.get("error"):
                raise RuntimeError(result["error"])
            test_plan = jsonable(result["test_plan"])
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            plan, applied = self.store.transition_plan(
                plan_id, {"generating"}, job_id=job_id, status="failed", error=msg,
                failure_reason="generation_error", updated_at=utc_now())
            self.store.remove_plan_temp_files(plan_id)
            if not applied and plan is not None and plan.get("status") == "cancelled":
                self._finish_cancelled(job, plan_id)
                return
            self.store.log_activity("planner", "generate_plan", "failed", msg, {"plan_id": plan_id})
            raise
        plan, applied = self.store.transition_plan(
            plan_id, {"generating"}, job_id=job_id, status="draft", test_plan=test_plan,
            error=None, updated_at=utc_now(),
        )
        if not applied:
            # Cancelled, reconciled or deleted while the LLM call was in flight.
            if plan is not None and plan.get("status") == "cancelled":
                self._finish_cancelled(job, plan_id)
                return
            raise RuntimeError("Plan was changed or deleted during generation; result discarded.")
        n = len(test_plan.get("experiments") or [])
        self.store.log_activity("planner", "generate_plan", "completed",
                                f"{n} experiment(s) proposed", {"plan_id": plan_id})

    def _finish_cancelled(self, job: dict[str, Any], plan_id: str) -> None:
        self.store.remove_plan_temp_files(plan_id)
        self._update(job, status="cancelled", stage="cancelled",
                     error="Plan generation was cancelled.")
        logger.info("planner job %s cancelled (plan %s)", job["job_id"], plan_id)

    def _run_execution(self, job: dict[str, Any], run_id: str) -> None:
        from stacktester.executor import build_executor_graph

        run = self.store.get_run(run_id)
        if run is None:
            raise RuntimeError(f"run {run_id} not found")

        def set_status(r: dict[str, Any]) -> None:
            r["status"] = "running"
            r["started_at"] = utc_now()
        self.store.mutate_run(run_id, set_status)
        self.store.log_activity("executor", "execute_plan", "started", run.get("name", ""),
                                {"run_id": run_id})

        state = {
            "plan": run["plan"],
            "proxy_api_map": dict(self.s.proxy_api_map),
            "healthcheck_url": self.s.healthcheck_url,
            "api_base_url": self.s.api_base_url,
            "compose_project_dir": str(self.s.project_root),
            **self.s.executor_options(),
        }
        self._update(job, recovery_window_seconds=self.s.recovery_window_seconds)
        n = len(run["plan"].get("execution_order") or [])
        config = {"recursion_limit": 2 * n + 10}
        try:
            for update in build_executor_graph().stream(state, config=config, stream_mode="updates"):
                for _node, delta in (update or {}).items():
                    if delta:
                        self._apply_delta(job, run_id, delta)
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"

            def fail(r: dict[str, Any]) -> None:
                r.update(status="failed", error=msg, finished_at=utc_now(), logs=job["logs"][-2000:])
            self.store.mutate_run(run_id, fail)
            self.store.log_activity("executor", "execute_plan", "failed", msg, {"run_id": run_id})
            raise

        def done(r: dict[str, Any]) -> None:
            r.update(status="completed", finished_at=utc_now(), logs=job["logs"][-2000:])
        final = self.store.mutate_run(run_id, done) or {}
        # The executor's overall_status is health-check based; report counts instead so
        # the feed never contradicts the per-experiment resilience classification.
        n_done = len(final.get("results") or [])
        self.store.log_activity("executor", "execute_plan", "completed",
                                f"{final.get('name', '')}: {n_done} experiment(s) executed",
                                {"run_id": run_id})

    def _apply_delta(self, job: dict[str, Any], run_id: str, delta: dict[str, Any]) -> None:
        def apply(r: dict[str, Any]) -> None:
            if "results" in delta:
                r["results"] = jsonable(delta["results"])
                self._update(job, completed_experiments=len(r["results"]))
            if "analyses" in delta:
                analyses = r.setdefault("analyses", {})
                for a in delta["analyses"] or []:
                    eid = a.get("experiment_id")
                    if eid and eid not in analyses:
                        analyses[eid] = _analysis_record(a, source="executor")
                        self.store.log_activity(
                            "analyzer", "generate_rca", analyses[eid]["status"], eid,
                            {"run_id": run_id, "experiment_id": eid},
                        )
            if "partitioned_proxies" in delta:
                self._update(job, partitioned_proxies=jsonable(delta["partitioned_proxies"]))
            if "cleanup_audit" in delta:
                r["cleanup_audit"] = jsonable(delta["cleanup_audit"])
            if "report" in delta:
                r["report"] = jsonable(delta["report"])
                r["overall_status"] = r["report"].get("overall_status")
            r["logs"] = job["logs"][-2000:]
        self.store.mutate_run(run_id, apply)

    def emergency_cleanup(self) -> dict[str, Any] | None:
        """Called on server shutdown while an execution is still running.

        Job threads are daemons and are killed without running the executor's
        ``finally`` cleanup, so the same final sweep runs here: StackTester-owned
        toxics are removed and proxies partitioned by the running plan are
        re-enabled. Unrelated toxics are never touched. The audit is stored on
        the run so the next start reports it.
        """
        from stacktester.executor import _sweep_instances

        job = self.execution_running()
        if job is None:
            return None
        run_id = (job.get("ref") or {}).get("run_id")
        partitioned = {(u, n) for u, n in job.get("partitioned_proxies") or []}
        run = self.store.get_run(run_id) if run_id else None
        current = job.get("current_experiment")
        for exp in ((run or {}).get("plan") or {}).get("experiments") or []:
            if not isinstance(exp, dict) or exp.get("fault_type") != "partition":
                continue
            # The in-flight partition is not in partitioned_proxies until its node returns.
            if exp.get("experiment_id") == current:
                url = self.s.proxy_api_map.get(exp.get("target_service", ""))
                if url:
                    partitioned.add((url, exp["target_service"]))
        logger.warning("Shutdown during execution %s: running final Toxiproxy sweep", run_id)
        audit = _sweep_instances(self.s.proxy_api_map, partitioned)
        audit["trigger"] = "server_shutdown"
        if run_id:
            def keep(r: dict[str, Any]) -> None:
                r["cleanup_audit"] = jsonable(audit)
            self.store.mutate_run(run_id, keep)
        self.store.log_activity(
            "executor", "shutdown_cleanup", "completed" if audit["clean"] else "failed",
            "; ".join(audit["warnings"]) or "Toxiproxy state verified clean",
            {"run_id": run_id} if run_id else None)
        return audit

    def _run_analysis(self, job: dict[str, Any], run_id: str, experiment_id: str) -> None:
        from stacktester.analyzer import AnalysisFailed, analyze_experiment
        from stacktester.models import ResilienceTest

        run = self.store.get_run(run_id)
        if run is None:
            raise RuntimeError(f"run {run_id} not found")
        config = self.store.experiment_config(run, experiment_id)
        result = next((r for r in run.get("results") or []
                       if r.get("experiment_id") == experiment_id), None)
        if config is None or result is None:
            raise RuntimeError("experiment configuration or result not found")

        self._update(job, stage="analysis")
        self.store.log_activity("analyzer", "generate_rca", "started", experiment_id,
                                {"run_id": run_id, "experiment_id": experiment_id})
        try:
            # Same model factory (stacktester.llm_config) as the executor's analysis.
            analysis = analyze_experiment(
                experiment=ResilienceTest(**config),
                result=result,
                compose_project_dir=str(self.s.project_root),
                reports_dir=self.s.reports_dir,
                source="dashboard",
            )
        except AnalysisFailed as exc:
            analysis = exc.record          # persisted so the dashboard can show why
        record = _analysis_record(analysis, source="dashboard")

        def store_it(r: dict[str, Any]) -> None:
            r.setdefault("analyses", {})[experiment_id] = record
        self.store.mutate_run(run_id, store_it)
        self.store.log_activity("analyzer", "generate_rca", record["status"], experiment_id,
                                {"run_id": run_id, "experiment_id": experiment_id})
        if record["status"] == "failed":
            raise RuntimeError(record.get("error") or record["rca_markdown"])


# Optional fields written by the Analyzer since prompt v2.0; older records lack them.
_ANALYSIS_EXTRAS = ("analyzer", "validation_status", "validation", "evidence_summary",
                    "raw_llm_output", "error")


def _analysis_record(analysis: dict[str, Any], source: str) -> dict[str, Any]:
    markdown = analysis.get("rca_markdown") or ""
    failed = analysis.get("status") == "failed" or (
        not analysis.get("report_path") and markdown.startswith("Analysis failed"))
    record = {
        "status": "failed" if failed else "completed",
        "rca_markdown": markdown,
        "report_path": analysis.get("report_path") or None,
        "missing_sections": analysis.get("missing_sections") or [],
        "generated_at": analysis.get("generated_at") or utc_now(),
        "source": source,
    }
    for key in _ANALYSIS_EXTRAS:
        if analysis.get(key) is not None:
            record[key] = jsonable(analysis[key])
    if isinstance(record.get("analyzer"), dict):
        record["analyzer"]["source"] = source
    return record
