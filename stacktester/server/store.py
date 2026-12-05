"""File-based persistence for dashboard plans, runs and RCA reports.

Nothing here computes metrics or scores: experiment results are stored exactly
as the executor produced them (``ExperimentResult`` dumps, including the
``resilience_assessment`` from ``stacktester.resilience``).

Layout (all JSON, written atomically):

    data/plans/<plan_id>.json   planner output + approval state
    data/runs/<run_id>.json     one executor invocation: plan, results, RCA text, logs
    data/batches/<batch_id>.json  multi-experiment analysis: selection, per-experiment
                                status and RCA references, consolidated report
    data/activity.jsonl         append-only agent activity feed

Read-only sources that pre-date the dashboard are also exposed:

    execution_report.json       last CLI run (``run_executor.py``)
    reports/*.md                RCA reports written by the analyzer
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from pydantic_core import to_jsonable_python

from stacktester.server.config import Settings

LEGACY_RUN_ID = "legacy-execution-report"
RECORD_SEP = "__"
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# ── Backward compatibility with records written before the terminology migration ──
# Plan records store the Resilience Planning Agent's output under PLAN_KEY. Files
# written by earlier versions used LEGACY_PLAN_KEY; they are read (never rewritten
# on load) and exposed under PLAN_KEY so the API contract is the same for both.
PLAN_KEY = "test_plan"
LEGACY_PLAN_KEY = "chaos_plan"
# Report filename prefixes, current first. The legacy prefix only matches report
# files that already exist on disk; new reports always use the current prefix.
REPORT_PREFIXES = ("stacktester_report_", "chaos_report_")
_REPORT_FILE = re.compile(rf"^(?:{'|'.join(map(re.escape, REPORT_PREFIXES))})(.+)\.md$")
_GENERATED = re.compile(r"^_Generated:\s*(.+?)_\s*$", re.MULTILINE)
_LOCK = threading.RLock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    return f"{prefix}-{stamp}-{secrets.token_hex(3)}"


def is_safe_id(value: str) -> bool:
    return bool(_SAFE_ID.match(value or "")) and ".." not in value


def record_id(run_id: str, experiment_id: str) -> str:
    return f"{run_id}{RECORD_SEP}{experiment_id}"


def split_record_id(rid: str) -> tuple[str, str] | None:
    run_id, sep, exp_id = rid.partition(RECORD_SEP)
    if not sep or not is_safe_id(run_id) or not is_safe_id(exp_id):
        return None
    return run_id, exp_id


def jsonable(value: Any) -> Any:
    return to_jsonable_python(value)


def _read_json(path: Path, attempts: int = 10, delay: float = 0.02) -> Any | None:
    """Parsed JSON, or None when the file is missing or unreadable.

    On Windows, opening a file while another thread atomically replaces it can
    fail with a transient ``PermissionError``; retry briefly so polling readers
    never see a record "disappear" mid-write.
    """
    for attempt in range(attempts):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except PermissionError:
            if attempt == attempts - 1:
                return None
            time.sleep(delay)
        except (OSError, ValueError):
            return None
    return None


def _replace(tmp: Path, path: Path, attempts: int = 20, delay: float = 0.05) -> None:
    """``os.replace`` with retries.

    On Windows the rename fails with ``PermissionError`` while another handle
    (for example a concurrent reader serving the dashboard's polling) has the
    destination open. That transient failure previously left a plan stuck in
    'generating' with its new content orphaned in a ``.tmp`` file.
    """
    for attempt in range(attempts):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(delay)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(jsonable(data), indent=2, ensure_ascii=False), encoding="utf-8")
        _replace(tmp, path)
    except BaseException:
        # Never leave this write's temporary file behind; the destination is unchanged.
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def normalize_plan_record(plan: Any) -> Any:
    """Expose a plan record written by an earlier version under ``PLAN_KEY``.

    Only the in-memory dict is changed; the file on disk is left as it is until
    the plan's status next changes (approval, execution, ...), when it is saved
    with the current key.
    """
    if isinstance(plan, dict) and PLAN_KEY not in plan and LEGACY_PLAN_KEY in plan:
        plan[PLAN_KEY] = plan.pop(LEGACY_PLAN_KEY)
    return plan


def plan_temp_pattern(plan_id: str) -> re.Pattern[str]:
    """Temporary files written by ``_write_json`` for exactly this plan."""
    return re.compile(rf"^{re.escape(plan_id)}\.json\.[0-9a-f]{{8}}\.tmp$")


class Store:
    def __init__(self, settings: Settings) -> None:
        self.s = settings

    # ── plans ────────────────────────────────────────────────
    def save_plan(self, plan: dict[str, Any]) -> None:
        with _LOCK:
            _write_json(self.s.plans_dir / f"{plan['plan_id']}.json", plan)

    def get_plan(self, plan_id: str) -> dict[str, Any] | None:
        if not is_safe_id(plan_id):
            return None
        return normalize_plan_record(_read_json(self.s.plans_dir / f"{plan_id}.json"))

    def list_plans(self) -> list[dict[str, Any]]:
        plans = [normalize_plan_record(p) for p in (_read_json(f) for f in self._files(self.s.plans_dir)) if p]
        return sorted(plans, key=lambda p: p.get("created_at", ""), reverse=True)

    def update_plan(self, plan_id: str, **changes: Any) -> dict[str, Any] | None:
        with _LOCK:
            plan = self.get_plan(plan_id)
            if plan is None:
                return None
            plan.update(changes)
            self.save_plan(plan)
            return plan

    def transition_plan(self, plan_id: str, from_statuses: Iterable[str],
                        job_id: str | None = None,
                        **changes: Any) -> tuple[dict[str, Any] | None, bool]:
        """Compare-and-set: apply ``changes`` only if the plan's current status is
        in ``from_statuses`` (and, when ``job_id`` is given, the plan's
        ``generation_job_id`` matches). Returns ``(current_plan, applied)``.

        This is what keeps cancellation, completion, failure and stale-generation
        reconciliation from overwriting each other.
        """
        with _LOCK:
            plan = self.get_plan(plan_id)
            if plan is None:
                return None, False
            if plan.get("status") not in set(from_statuses):
                return plan, False
            if job_id is not None and plan.get("generation_job_id") != job_id:
                return plan, False
            plan.update(changes)
            self.save_plan(plan)
            return plan, True

    def plan_temp_files(self, plan_id: str) -> list[Path]:
        if not is_safe_id(plan_id) or not self.s.plans_dir.is_dir():
            return []
        pattern = plan_temp_pattern(plan_id)
        return sorted(p for p in self.s.plans_dir.iterdir() if p.is_file() and pattern.match(p.name))

    def remove_plan_temp_files(self, plan_id: str) -> list[str]:
        """Delete leftover temporary files of this plan only (exact name pattern)."""
        removed = []
        with _LOCK:
            for path in self.plan_temp_files(plan_id):
                try:
                    path.unlink()
                    removed.append(path.name)
                except FileNotFoundError:
                    continue
        return removed

    def delete_plan(self, plan_id: str, guard=None) -> dict[str, Any] | None:
        """Delete one plan file and its own temporary files.

        ``guard(plan)`` runs under the store lock and may raise to refuse the
        deletion. Nothing else is touched: runs, reports and logs that reference
        the plan keep their own copies. Returns None if the plan does not exist.
        """
        if not is_safe_id(plan_id):
            return None
        with _LOCK:
            path = self.s.plans_dir / f"{plan_id}.json"
            plan = _read_json(path) if path.is_file() else None
            if plan is None:
                return None
            if guard is not None:
                guard(plan)
            removed = []
            try:
                path.unlink()
                removed.append(path.name)
            except FileNotFoundError:
                pass
            removed += self.remove_plan_temp_files(plan_id)
            return {"plan_id": plan_id, "removed_files": removed}

    # ── runs ─────────────────────────────────────────────────
    def save_run(self, run: dict[str, Any]) -> None:
        with _LOCK:
            _write_json(self.s.runs_dir / f"{run['run_id']}.json", run)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        if run_id == LEGACY_RUN_ID:
            return self.legacy_run()
        if not is_safe_id(run_id):
            return None
        return _read_json(self.s.runs_dir / f"{run_id}.json")

    def list_runs(self, include_legacy: bool = True) -> list[dict[str, Any]]:
        runs = [r for r in (_read_json(f) for f in self._files(self.s.runs_dir)) if r]
        if include_legacy and (legacy := self.legacy_run()):
            runs.append(legacy)
        return sorted(runs, key=lambda r: r.get("created_at", ""), reverse=True)

    def mutate_run(self, run_id: str, fn) -> dict[str, Any] | None:
        """Read-modify-write a run under the store lock."""
        with _LOCK:
            run = self.get_run(run_id)
            if run is None or run.get("source") == "legacy":
                return None
            fn(run)
            self.save_run(run)
            return run

    def mark_interrupted_runs(self) -> int:
        """Runs left 'queued'/'running' by a previous server process cannot resume."""
        count = 0
        for run in self.list_runs(include_legacy=False):
            if run.get("status") in ("queued", "running"):
                def _mark(r: dict[str, Any]) -> None:
                    r["status"] = "interrupted"
                    r["finished_at"] = r.get("finished_at") or utc_now()
                    r["error"] = (r.get("error") or "") + (
                        " Server stopped before the run finished; verify the Toxiproxy "
                        "state (an injected fault may not have been removed)."
                    ).strip()
                self.mutate_run(run["run_id"], _mark)
                count += 1
        return count

    # ── multi-experiment analysis batches ────────────────────
    def save_batch(self, batch: dict[str, Any]) -> None:
        with _LOCK:
            batch["updated_at"] = utc_now()
            _write_json(self.s.batches_dir / f"{batch['batch_id']}.json", batch)

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        if not is_safe_id(batch_id):
            return None
        return _read_json(self.s.batches_dir / f"{batch_id}.json")

    def list_batches(self) -> list[dict[str, Any]]:
        batches = [b for b in (_read_json(f) for f in self._files(self.s.batches_dir)) if b]
        return sorted(batches, key=lambda b: b.get("created_at", ""), reverse=True)

    def mutate_batch(self, batch_id: str, fn) -> dict[str, Any] | None:
        """Read-modify-write a batch under the store lock."""
        with _LOCK:
            batch = self.get_batch(batch_id)
            if batch is None:
                return None
            fn(batch)
            self.save_batch(batch)
            return batch

    def discard_batch(self, batch_id: str) -> None:
        """Remove a batch record that was created but never started (claim conflict)."""
        with _LOCK:
            path = self.s.batches_dir / f"{batch_id}.json"
            if is_safe_id(batch_id) and path.is_file():
                path.unlink()

    def mark_interrupted_batches(self) -> int:
        """Batches left queued/running by a previous server process stop and can be retried."""
        count = 0
        for batch in self.list_batches():
            if batch.get("status") not in ("queued", "running"):
                continue

            def _mark(b: dict[str, Any]) -> None:
                b["status"] = "interrupted"
                b["finished_at"] = b.get("finished_at") or utc_now()
                b["error"] = "The server stopped before this analysis batch finished. Retry to continue."
                b["current_record_id"] = None
                b["stage"] = None
                for item in b.get("experiments") or []:
                    if item.get("status") == "running":
                        item.update(status="failed", error="Interrupted by a server restart.",
                                    finished_at=utc_now())
                cons = b.get("consolidated") or {}
                if cons.get("status") == "running":
                    cons.update(status="failed", error="Interrupted by a server restart.")
            self.mutate_batch(batch["batch_id"], _mark)
            count += 1
        return count

    def legacy_run(self) -> dict[str, Any] | None:
        """Expose the CLI's execution_report.json as a read-only run."""
        path = self.s.legacy_execution_report
        report = _read_json(path) if path.exists() else None
        if not isinstance(report, dict) or not isinstance(report.get("results"), list):
            return None
        results = [r for r in report["results"] if isinstance(r, dict)]
        started = [r.get("started_at") for r in results if r.get("started_at")]
        finished = [r.get("finished_at") for r in results if r.get("finished_at")]
        created = min(started) if started else datetime.fromtimestamp(
            path.stat().st_mtime, timezone.utc).isoformat()
        return {
            "run_id": LEGACY_RUN_ID,
            "source": "legacy",
            "name": "CLI run (execution_report.json)",
            "status": "completed",
            "created_at": created,
            "started_at": created,
            "finished_at": max(finished) if finished else created,
            "plan": None,
            "plan_id": None,
            "results": results,
            "analyses": {},
            "report": report,
            "overall_status": report.get("overall_status"),
            "error": None,
            "logs": [],
        }

    # ── experiment records (one executed experiment inside a run) ─
    def iter_records(self) -> Iterable[tuple[dict[str, Any], dict[str, Any]]]:
        for run in self.list_runs():
            for result in run.get("results") or []:
                yield run, result

    def get_record(self, rid: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        parts = split_record_id(rid)
        if parts is None:
            return None
        run = self.get_run(parts[0])
        if run is None:
            return None
        for result in run.get("results") or []:
            if result.get("experiment_id") == parts[1]:
                return run, result
        return None

    @staticmethod
    def experiment_config(run: dict[str, Any], experiment_id: str) -> dict[str, Any] | None:
        plan = run.get("plan") or {}
        for exp in plan.get("experiments") or []:
            if exp.get("experiment_id") == experiment_id:
                return exp
        return None

    # ── RCA reports ──────────────────────────────────────────
    def report_files(self) -> list[Path]:
        if not self.s.reports_dir.is_dir():
            return []
        return sorted(
            (p for p in self.s.reports_dir.glob("*.md") if p.is_file()),
            key=lambda p: p.stat().st_mtime, reverse=True,
        )

    def report_file(self, filename: str) -> Path | None:
        """Look a report up by exact name from the directory listing (no path joins)."""
        for path in self.report_files():
            if path.name == filename:
                return path
        return None

    @staticmethod
    def report_experiment_id(filename: str) -> str | None:
        m = _REPORT_FILE.match(filename)
        return m.group(1) if m else None

    @staticmethod
    def report_generated_at(text: str, fallback: float) -> str:
        m = _GENERATED.search(text[:500])
        if m:
            return m.group(1).strip()
        return datetime.fromtimestamp(fallback, timezone.utc).isoformat()

    # ── activity feed ────────────────────────────────────────
    def log_activity(self, agent: str, action: str, status: str, detail: str = "",
                     ref: dict[str, Any] | None = None) -> None:
        entry = {"timestamp": utc_now(), "agent": agent, "action": action,
                 "status": status, "detail": detail, "ref": ref or {}}
        with _LOCK:
            self.s.data_dir.mkdir(parents=True, exist_ok=True)
            with self.s.activity_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def recent_activity(self, limit: int = 20) -> list[dict[str, Any]]:
        path = self.s.activity_file
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
        out = []
        for line in reversed(lines):
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    # ── internal ─────────────────────────────────────────────
    @staticmethod
    def _files(directory: Path) -> list[Path]:
        if not directory.is_dir():
            return []
        return [p for p in directory.glob("*.json") if p.is_file()]
