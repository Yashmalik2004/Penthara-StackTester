#!/usr/bin/env python3
"""
Entry point: execute a chaos plan against the live ensemble.

Usage:
    python run_executor.py                    # uses ./chaos_plan.json
    python run_executor.py path/to/plan.json  # custom plan
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

from stacktester.executor import build_executor_graph

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("run_executor")


def main() -> None:
    plan_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("chaos_plan.json")
    if not plan_path.exists():
        log.error("File not found: %s", plan_path)
        sys.exit(1)

    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    log.info("Loaded plan: %d experiments from %s", plan.get("total_experiments", 0), plan_path)

    graph = build_executor_graph()

    project_dir = str(plan_path.resolve().parent)

    log.info("Starting execution (with RCA analysis after each experiment)...")
    result = graph.invoke({
        "plan": plan,
        "proxy_api_map": {
            "redis": "http://localhost:8474",
            "postgres": "http://localhost:8475",
        },
        "healthcheck_url": "http://localhost:8081/health",
        "compose_project_dir": project_dir,
    })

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
    analyses = result.get("analyses", [])
    analysis_map = {a["experiment_id"]: a for a in analyses}

    for r in report["results"]:
        icon = {"healthy": "+", "degraded": "~", "failed": "!"}
        sym = icon.get(r["status"], "?")
        rca_path = analysis_map.get(r["experiment_id"], {}).get("report_path", "")
        rca_info = f"  RCA: {rca_path}" if rca_path else ""
        print(f"  [{sym}] {r['experiment_id']:<30} {r['fault_type']:<12} → {r['status']}{rca_info}")
    print("-" * 70)


if __name__ == "__main__":
    main()
