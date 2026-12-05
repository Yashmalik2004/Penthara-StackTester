"""Background jobs that run the existing agents off the FastAPI event loop.

* planner   → ``build_planner_graph().invoke(...)``
* execution → ``build_executor_graph().stream(...)`` (baseline → fault → recovery
              → metrics → resilience → saved evidence, exactly as ``run_executor.py``).
              The executor never starts an analysis.
* analysis  → ``analyzer.analyze_experiment(...)`` for one completed experiment,
              started only by an explicit request (``POST /experiments/{id}/analyze``,
              the dashboard's "Start Analysis"). It loads the evidence the executor
              saved; it never re-runs the experiment or touches Toxiproxy.
* batch     → up to five explicitly selected experiments analysed one after the
              other with the same ``analyze_experiment`` (each from its own saved
              evidence, each saved as its own RCA), then one consolidated report
              from ``consolidated_analysis.consolidate`` — the same agent, another task.

An experiment can be claimed by only one analysis or batch job at a time.

Live progress comes from LangGraph node updates (results/evidence as each node
completes), the executor's own log lines captured per job thread, and the
analyzer's stage callback. No resilience-test logic is re-implemented here.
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
    "during_fault", "health_check", "cleanup", "recovery", "collecting_evidence",
    "verifying_cleanup", "summarizing", "completed",
]

# Analysis job stages: "initializing", then the analyzer's own ANALYSIS_STAGES.
ANALYSIS_JOB_STAGES = [
    "initializing", "loading_evidence", "evaluating_metrics", "examining_logs",
    "generating_rca", "validating", "saving", "completed",
]


class AnalysisInProgress(RuntimeError):
    """An analysis job for this experiment is already queued or running."""

    def __init__(self, message: str, record_ids: list[str] | None = None) -> None:
        super().__init__(message)
        self.record_ids = record_ids or []


MAX_BATCH_EXPERIMENTS = 5

# Batch job stages: per-experiment analyzer stages plus the batch's own steps.
BATCH_JOB_STAGES = [
    "initializing_batch", "loading_evidence", "evaluating_metrics", "examining_logs",
    "generating_rca", "validating", "saving", "moving_to_next",
    "generating_consolidated", "validating_consolidated", "saving_consolidated", "completed",
]

STAGE_MESSAGES = {
    "initializing_batch": "Initializing multi-experiment analysis",
    "loading_evidence": "Loading experiment evidence",
    "evaluating_metrics": "Evaluating metrics and recovery behaviour",
    "examining_logs": "Examining logs and health checks",
    "generating_rca": "Generating individual RCA",
    "validating": "Validating report",
    "saving": "Saving analysis results",
    "moving_to_next": "Moving to next experiment",
    "generating_consolidated": "Generating consolidated report",
    "validating_consolidated": "Validating consolidated report",
    "saving_consolidated": "Saving consolidated report",
}

_ACTIVE = ("queued", "running")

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
    (re.compile(r"^node: collect_evidence"), "collecting_evidence"),
    (re.compile(r"^node: final_cleanup"), "verifying_cleanup"),
    (re.compile(r"^node: summarize"), "summarizing"),
]
_EXP_START = re.compile(r"^━━━ \[(\d+)/(\d+)\] (\S+)")

# Fraction of one experiment completed when a stage *starts*.
_STAGE_FRACTION = {
    "preflight": 0.0, "cooldown": 0.0, "baseline": 0.06, "injecting_fault": 0.10,
    "during_fault": 0.12, "health_check": 0.57, "cleanup": 0.59, "recovery": 0.62,
    "collecting_evidence": 0.92,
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
        # experiment record id → job id of the analysis/batch job that owns it
        self._claims: dict[str, str] = {}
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

    # ── analysis claims ──────────────────────────────────────
    def _claimer(self, rid: str) -> dict[str, Any] | None:
        job = self._jobs.get(self._claims.get(rid, ""))
        return job if job and job["status"] in _ACTIVE else None

    def active_analysis(self, rid: str) -> dict[str, Any] | None:
        """The job analysing this experiment right now (single job, or a batch on this experiment)."""
        with self._lock:
            job = self._claimer(rid)
            if job is None:
                return None
            if job["kind"] == "analysis" or job.get("current_record_id") == rid:
                return self._view(job, include_logs=False)
        return None

    def queued_in_batch(self, rid: str) -> str | None:
        """Batch id when this experiment is waiting its turn in a running batch."""
        with self._lock:
            job = self._claimer(rid)
            if job and job["kind"] == "batch" and job.get("current_record_id") != rid:
                return job["ref"].get("batch_id")
        return None

    def analysing_record_ids(self) -> set[str]:
        with self._lock:
            return {rid for rid in self._claims if self.active_analysis(rid) is not None}

    def _claim_or_raise(self, rids: list[str], job_id: str) -> None:
        """Caller holds ``self._lock``. Claim all or none."""
        busy = [rid for rid in rids if self._claimer(rid) is not None]
        if busy:
            raise AnalysisInProgress(
                "Analysis is already running for this experiment." if len(rids) == 1 else
                f"{len(busy)} selected experiment(s) are already being analysed: {', '.join(busy)}.", busy)
        for rid in rids:
            self._claims[rid] = job_id

    def _release(self, job_id: str, rids: list[str] | None = None) -> None:
        with self._lock:
            for rid in list(self._claims if rids is None else rids):
                if self._claims.get(rid) == job_id:
                    del self._claims[rid]

    def start_analysis(self, rid: str, run_id: str, experiment_id: str) -> dict[str, Any]:
        """Start an explicitly requested analysis. Raises AnalysisInProgress on a duplicate."""
        with self._lock:   # check and register atomically: two clicks → one job
            job_id = new_id("analysis")
            self._claim_or_raise([rid], job_id)
            job = self._new_job("analysis", {"record_id": rid, "run_id": run_id,
                                             "experiment_id": experiment_id}, job_id=job_id)
            job["stage"] = "initializing"
        self._spawn(job, self._run_analysis, run_id, experiment_id)
        return self._view(job)

    def start_batch(self, batch: dict[str, Any]) -> dict[str, Any]:
        """Start (or resume) a multi-experiment analysis batch. Raises AnalysisInProgress."""
        rids = [i["record_id"] for i in batch["experiments"]
                if i.get("status") not in ("completed", "reused")]
        with self._lock:
            job_id = new_id("batch")
            self._claim_or_raise(rids, job_id)
            job = self._new_job("batch", {"batch_id": batch["batch_id"]}, job_id=job_id)
            job["stage"] = "initializing_batch"
            job["total_experiments"] = len(batch["experiments"])
            job["completed_experiments"] = sum(
                1 for i in batch["experiments"] if i.get("status") in ("completed", "reused"))
        self.store.mutate_batch(batch["batch_id"], lambda b: b.update(
            job_id=job_id, status="queued", error=None, finished_at=None,
            stage="initializing_batch", message=STAGE_MESSAGES["initializing_batch"]))
        self._spawn(job, self._run_batch, batch["batch_id"])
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
                self._release(job["job_id"])        # never leave an experiment claimed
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
        elif job["kind"] == "analysis":
            view["stages"] = ANALYSIS_JOB_STAGES
        elif job["kind"] == "batch":
            view["stages"] = BATCH_JOB_STAGES
        return view

    @staticmethod
    def _progress(job: dict[str, Any]) -> float:
        if job["status"] == "completed":
            return 1.0
        if job["kind"] in ("analysis", "batch"):
            return 0.0   # no time-based estimate for LLM calls; the UI shows stages and counts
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
            if "evidence" in delta:
                # Saved before the run is marked completed; loaded by a later analysis.
                saved = r.setdefault("evidence", {})
                for item in delta["evidence"] or []:
                    eid = item.get("experiment_id")
                    if eid and eid not in saved:
                        saved[eid] = jsonable(item.get("logs") or {})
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
        record = self._analyze_one(run_id, experiment_id,
                                   progress=lambda stage: self._update(job, stage=stage))
        if record["status"] == "failed":
            raise RuntimeError(record.get("error") or record["rca_markdown"])

    def _analyze_one(self, run_id: str, experiment_id: str,
                     progress: Callable[[str], None]) -> dict[str, Any]:
        """Analyse ONE experiment from its own saved evidence and store its own RCA.

        Shared by single analyses and batches. Never raises: failures are returned
        (and stored) as a failed record. A failed regeneration never replaces an
        existing completed report; replaced reports are kept in ``analysis_history``.
        """
        from stacktester import evidence as evidence_mod
        from stacktester.analyzer import AnalysisFailed, analyze_experiment
        from stacktester.models import ResilienceTest

        self.store.log_activity("analyzer", "generate_rca", "started", experiment_id,
                                {"run_id": run_id, "experiment_id": experiment_id})
        try:
            run = self.store.get_run(run_id)
            if run is None:
                raise RuntimeError(f"run {run_id} not found")
            config = self.store.experiment_config(run, experiment_id)
            result = next((r for r in run.get("results") or []
                           if r.get("experiment_id") == experiment_id), None)
            if config is None or result is None:
                raise RuntimeError("experiment configuration or result not found")
            # This experiment's own evidence only; nothing is shared between experiments.
            saved_logs = (run.get("evidence") or {}).get(experiment_id)
            if saved_logs is None:
                progress("loading_evidence")
                # Runs recorded before evidence was saved at execution time: read the
                # experiment-window logs from Docker now and say so in the evidence.
                logger.info("No saved evidence for %s; reading logs from Docker", experiment_id)
                logs = evidence_mod.collect_window_logs(
                    evidence_mod.experiment_window(result),
                    compose_project_dir=str(self.s.project_root))
                logs.limitations.append(
                    "These logs were not saved when the experiment ran; they were read from "
                    "Docker when the analysis started and may be incomplete (rotated or "
                    "recreated containers).")
                saved_logs = logs
            # Model from stacktester.llm_config; evidence as saved by the executor.
            analysis = analyze_experiment(
                experiment=ResilienceTest(**config),
                result=result,
                compose_project_dir=str(self.s.project_root),
                reports_dir=self.s.reports_dir,
                source="dashboard",
                saved_logs=saved_logs,
                progress=progress,
            )
        except AnalysisFailed as exc:
            analysis = exc.record          # persisted so the dashboard can show why
        except Exception as exc:  # noqa: BLE001 — reported per experiment, never fatal
            logger.exception("analysis of %s failed", experiment_id)
            message = f"{type(exc).__name__}: {exc}"
            analysis = {"status": "failed", "rca_markdown": f"Analysis failed: {message}",
                        "report_path": "", "error": message}
        record = _analysis_record(analysis, source="dashboard")

        def store_it(r: dict[str, Any]) -> None:
            analyses = r.setdefault("analyses", {})
            previous = analyses.get(experiment_id)
            if previous and previous.get("status") == "completed":
                history = r.setdefault("analysis_history", {}).setdefault(experiment_id, [])
                if record["status"] == "failed":
                    history.append(record)            # keep the existing report current
                    return
                history.append(previous)
            analyses[experiment_id] = record
        self.store.mutate_run(run_id, store_it)
        self.store.log_activity("analyzer", "generate_rca", record["status"], experiment_id,
                                {"run_id": run_id, "experiment_id": experiment_id})
        return record

    # ── multi-experiment batch ───────────────────────────────
    def _batch_progress(self, job: dict[str, Any], batch_id: str, stage: str, message: str,
                        **changes: Any) -> None:
        self._update(job, stage=stage, **{k: v for k, v in changes.items()
                                          if k in ("current_record_id", "current_experiment",
                                                   "completed_experiments")})
        self.store.mutate_batch(batch_id, lambda b: b.update(
            stage=stage, message=message,
            **{k: v for k, v in changes.items() if k in ("current_record_id", "current_index")}))

    def _run_batch(self, job: dict[str, Any], batch_id: str) -> None:
        try:
            self._run_batch_steps(job, batch_id)
        except Exception as exc:
            message = str(exc) or type(exc).__name__

            def fail(b: dict[str, Any]) -> None:
                if b.get("status") in ("queued", "running"):
                    b.update(status="failed", error=message, finished_at=utc_now())
                for item in b.get("experiments") or []:
                    if item.get("status") == "running":
                        item.update(status="failed", error=message, finished_at=utc_now())
                b.update(current_record_id=None, stage=None)
            self.store.mutate_batch(batch_id, fail)
            raise

    def _run_batch_steps(self, job: dict[str, Any], batch_id: str) -> None:
        from stacktester import llm_config
        from stacktester.analyzer import AnalysisFailed
        from stacktester.consolidated_analysis import ExperimentInput, consolidate

        batch = self.store.get_batch(batch_id)
        if batch is None:
            raise RuntimeError(f"batch {batch_id} not found")

        def begin(b: dict[str, Any]) -> None:
            b.update(status="running", started_at=b.get("started_at") or utc_now(),
                     attempts=int(b.get("attempts") or 0) + 1)
        self.store.mutate_batch(batch_id, begin)
        self._batch_progress(job, batch_id, "initializing_batch", STAGE_MESSAGES["initializing_batch"])
        self.store.log_activity("analyzer", "analyze_batch", "started",
                                f"{len(batch['experiments'])} experiment(s)", {"batch_id": batch_id})

        # Fail fast (before any experiment) when the shared Analyzer configuration cannot work.
        view = llm_config.settings_view()
        if not view.get("valid") or not view.get("api_key_configured"):
            msg = view.get("error") or (
                f"{view.get('api_key_env') or 'OPENAI_API_KEY'} is not set: the Resilience Analysis Agent "
                "cannot run. Set it in the backend environment, restart the backend and retry.")
            raise RuntimeError(msg)

        items = batch["experiments"]
        total = len(items)
        for idx, item in enumerate(items):
            if item.get("status") in ("completed", "reused"):
                continue
            rid, eid = item["record_id"], item["experiment_id"]
            label = f"Analysing experiment {idx + 1} of {total}: {eid}"

            def mark_running(b: dict[str, Any], i: int = idx) -> None:
                b["experiments"][i].update(status="running", error=None, started_at=utc_now(),
                                           finished_at=None, stage="loading_evidence")
            self.store.mutate_batch(batch_id, mark_running)
            self._batch_progress(job, batch_id, "loading_evidence", label, current_record_id=rid,
                                 current_index=idx, current_experiment=eid)

            def on_stage(stage: str, i: int = idx, label: str = label) -> None:
                self.store.mutate_batch(batch_id, lambda b: b["experiments"][i].update(stage=stage))
                self._batch_progress(job, batch_id, stage, f"{label} — {STAGE_MESSAGES.get(stage, stage)}")

            record = self._analyze_one(item["run_id"], eid, progress=on_stage)
            ok = record["status"] == "completed"

            def mark_done(b: dict[str, Any], i: int = idx) -> None:
                b["experiments"][i].update(
                    status="completed" if ok else "failed", stage=None, finished_at=utc_now(),
                    error=None if ok else (record.get("error") or record.get("rca_markdown")),
                    report_id=rid if ok else b["experiments"][i].get("report_id"),
                    report_path=record.get("report_path") if ok else b["experiments"][i].get("report_path"),
                    validation_status=record.get("validation_status") if ok else None,
                    generated_at=record.get("generated_at") if ok else None)
            batch = self.store.mutate_batch(batch_id, mark_done) or batch
            self._release(job["job_id"], [rid])
            done = sum(1 for i in batch["experiments"] if i.get("status") in ("completed", "reused"))
            self._update(job, completed_experiments=done)
            if idx < total - 1:
                self._batch_progress(job, batch_id, "moving_to_next", STAGE_MESSAGES["moving_to_next"],
                                     current_record_id=None)

        batch = self.store.get_batch(batch_id) or batch
        failed = [i for i in batch["experiments"] if i.get("status") not in ("completed", "reused")]
        if failed:
            msg = (f"{len(failed)} of {total} individual analyses failed "
                   f"({', '.join(i['experiment_id'] for i in failed)}). Successful reports are kept; "
                   "retry the failed experiments to continue. The consolidated report is generated "
                   "only after every selected experiment has a successful RCA.")

            def partial(b: dict[str, Any]) -> None:
                b.update(status="partially_failed", error=msg, finished_at=utc_now(),
                         current_record_id=None, stage=None, message=msg)
                b["consolidated"] = {"status": "not_started",
                                     "reason": "Waiting for every individual analysis to succeed."}
            self.store.mutate_batch(batch_id, partial)
            self.store.log_activity("analyzer", "analyze_batch", "failed", msg, {"batch_id": batch_id})
            raise RuntimeError(msg)

        # Consolidation: only from the saved individual reports + structured summaries.
        self._batch_progress(job, batch_id, "generating_consolidated",
                             STAGE_MESSAGES["generating_consolidated"], current_record_id=None)
        self.store.mutate_batch(batch_id, lambda b: b.update(consolidated={"status": "running"}))
        inputs = []
        for item in batch["experiments"]:
            run = self.store.get_run(item["run_id"]) or {}
            eid = item["experiment_id"]
            analysis = (run.get("analyses") or {}).get(eid) or {}
            result = next((r for r in run.get("results") or [] if r.get("experiment_id") == eid), None)
            config = self.store.experiment_config(run, eid) if run else None
            if analysis.get("status") != "completed" or result is None or config is None:
                raise RuntimeError(f"The individual RCA for {eid} is no longer available.")
            inputs.append(ExperimentInput(record_id=item["record_id"], report_id=item["record_id"],
                                          configuration=config, result=result, analysis=analysis))
        try:
            record = consolidate(
                batch_id, inputs, reports_dir=self.s.reports_dir, source="dashboard",
                progress=lambda st: self._batch_progress(job, batch_id, st, STAGE_MESSAGES.get(st, st)))
        except AnalysisFailed as exc:
            record = exc.record
        except Exception as exc:  # noqa: BLE001
            logger.exception("consolidation of %s failed", batch_id)
            record = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        record = jsonable(record)
        ok = record.get("status") == "completed"

        def finish(b: dict[str, Any]) -> None:
            b["consolidated"] = record
            b.update(status="completed" if ok else "failed", finished_at=utc_now(), stage=None,
                     current_record_id=None,
                     error=None if ok else f"Consolidated report failed: {record.get('error')}. "
                                           "Retry to generate it again; individual reports are kept.",
                     message="Multi-experiment analysis completed" if ok else "Consolidated report failed")
        self.store.mutate_batch(batch_id, finish)
        self.store.log_activity("analyzer", "analyze_batch", "completed" if ok else "failed",
                                f"{total} experiment(s)", {"batch_id": batch_id})
        if not ok:
            raise RuntimeError(record.get("error") or "Consolidated report failed.")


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
