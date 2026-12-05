#!/usr/bin/env python3
"""
Entry point: execute a resilience test plan against the live ensemble.

Usage:
    python run_executor.py                    # uses ./resilience_test_plan.json
    python run_executor.py path/to/plan.json  # custom plan
    python run_executor.py plan.json --cooldown 20 --recovery-window 30 --preflight-timeout 30
    python run_executor.py plan.json --analyze  # also run the Resilience Analysis Agent

The executor never calls the LLM on its own. It saves each experiment's evidence;
the Resilience Analysis Agent runs only when explicitly requested (``--analyze``
here, or "Start Analysis" in the dashboard).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from stacktester.executor import (
    DEFAULT_BANDWIDTH_PROBE_PAYLOAD_BYTES,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_PREFLIGHT_TIMEOUT_SECONDS,
    DEFAULT_RECOVERY_WINDOW_SECONDS,
    build_executor_graph,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("run_executor")

DEFAULT_PLAN_FILE = "resilience_test_plan.json"
# Plan file name written by run_planner.py before the terminology migration;
# used only when no plan path is given and the current default does not exist.
LEGACY_PLAN_FILE = "chaos_plan.json"


def _non_negative(value: str) -> float:
    v = float(value)
    if v < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return v


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Execute a StackTester resilience test plan.")
    ap.add_argument("plan", nargs="?", default=DEFAULT_PLAN_FILE, help="plan JSON path")
    ap.add_argument("--cooldown", type=_non_negative, default=DEFAULT_COOLDOWN_SECONDS,
                    help="seconds to wait after a fault before the next experiment (default %(default)s)")
    ap.add_argument("--recovery-window", type=_non_negative, default=DEFAULT_RECOVERY_WINDOW_SECONDS,
                    help="max seconds to observe recovery after cleanup (default %(default)s)")
    ap.add_argument("--preflight-timeout", type=_non_negative,
                    default=DEFAULT_PREFLIGHT_TIMEOUT_SECONDS,
                    help="max seconds to wait for the app to be ready before each experiment "
                         "(default %(default)s)")
    ap.add_argument("--bandwidth-payload", type=int, default=DEFAULT_BANDWIDTH_PROBE_PAYLOAD_BYTES,
                    help="probe value size in bytes for bandwidth experiments, 0 to disable "
                         "(default %(default)s)")
    ap.add_argument("--analyze", action="store_true",
                    help="after execution and cleanup verification, explicitly run the Resilience "
                         "Analysis Agent on each experiment's saved evidence (requires OPENAI_API_KEY)")
    return ap.parse_args(argv)


def analyze_results(plan: dict, result: dict, project_dir: str) -> list[dict]:
    """Explicitly requested analysis of an already finished execution (no re-run, no faults)."""
    from stacktester.analyzer import AnalysisFailed, analyze_experiment
    from stacktester.models import ResilienceTest

    configs = {e["experiment_id"]: e for e in plan.get("experiments") or []}
    saved = {e["experiment_id"]: e.get("logs") for e in result.get("evidence") or []}
    analyses = []
    for res in result.get("results") or []:
        eid = res["experiment_id"]
        if eid not in configs:
            continue
        try:
            analyses.append(analyze_experiment(
                ResilienceTest(**configs[eid]), res, compose_project_dir=project_dir,
                source="cli", saved_logs=saved.get(eid)))
        except AnalysisFailed as exc:
            analyses.append(exc.record)
    return analyses


def main() -> None:
    args = parse_args()
    plan_path = Path(args.plan)
    if not plan_path.exists() and args.plan == DEFAULT_PLAN_FILE and Path(LEGACY_PLAN_FILE).exists():
        log.warning("%s not found; using the plan file from an earlier version: %s",
                    DEFAULT_PLAN_FILE, LEGACY_PLAN_FILE)
        plan_path = Path(LEGACY_PLAN_FILE)
    if not plan_path.exists():
        log.error("File not found: %s", plan_path)
        sys.exit(1)

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    log.info("Loaded plan: %d experiments from %s", plan.get("total_experiments", 0), plan_path)

    graph = build_executor_graph()

    project_dir = str(plan_path.resolve().parent)

    log.info("Starting execution (analysis %s)...", "will run after execution" if args.analyze else "not requested")
    result = graph.invoke({
        "plan": plan,
        "proxy_api_map": {
            "redis": "http://localhost:8474",
            "postgres": "http://localhost:8475",
        },
        "healthcheck_url": "http://localhost:8081/health",
        "compose_project_dir": project_dir,
        "cooldown_seconds": args.cooldown,
        "recovery_window_seconds": args.recovery_window,
        "preflight_timeout_seconds": args.preflight_timeout,
        "bandwidth_probe_payload_bytes": max(0, args.bandwidth_payload),
    }, config={"recursion_limit": 2 * len(plan.get("execution_order") or []) + 10})

    if result.get("error"):
        log.error("Executor failed: %s", result["error"])
        sys.exit(1)

    report = result["report"]

    print("\n" + "=" * 70)
    print("  EXECUTION REPORT")
    print("=" * 70)
    print(json.dumps(report, indent=2, ensure_ascii=False))

    # Write report to file
    out_path = Path("execution_report.json")
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("Report written to %s", out_path)

    # Print summary table
    print("\n" + "-" * 70)
    print(f"  OVERALL: {report['overall_status']}")
    print("-" * 70)
    analyses = analyze_results(plan, result, project_dir) if args.analyze else []
    analysis_map = {a["experiment_id"]: a for a in analyses}

    for r in report["results"]:
        icon = {"healthy": "+", "degraded": "~", "failed": "!"}
        sym = icon.get(r["status"], "?")
        rca_path = analysis_map.get(r["experiment_id"], {}).get("report_path", "")
        rca_info = f"  RCA: {rca_path}" if rca_path else ("" if args.analyze else "  analysis not started")
        print(f"  [{sym}] {r['experiment_id']:<30} {r['fault_type']:<12} → {r['status']}{rca_info}")
        if not r.get("cleanup_ok", True):
            print(f"      CLEANUP FAILED: {'; '.join(r.get('cleanup_errors') or [])}")
    print("-" * 70)
    audit = report.get("cleanup_audit") or {}
    if audit:
        print(f"  Final Toxiproxy sweep: {'clean' if audit.get('clean') else 'NEEDS ATTENTION'}")
        for w in audit.get("warnings") or []:
            print(f"    ! {w}")
        print("-" * 70)


if __name__ == "__main__":
    main()
