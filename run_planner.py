#!/usr/bin/env python3
"""
Entry point: feed a docker-compose.yml to the LangGraph Resilience Planning Agent.

Usage:
    export OPENAI_API_KEY="sk-..."
    python run_planner.py                              # uses ./docker-compose.yml
    python run_planner.py path/to/docker-compose.yml   # custom path
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

from stacktester.planner import build_planner_graph

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
)
log = logging.getLogger("run_planner")


def main() -> None:
    compose_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("docker-compose.yml")
    if not compose_path.exists():
        log.error("File not found: %s", compose_path)
        sys.exit(1)

    compose_raw = compose_path.read_text(encoding="utf-8")
    log.info("Loaded %s (%d bytes)", compose_path, len(compose_raw))

    graph = build_planner_graph()

    log.info("Running planner graph...")
    result = graph.invoke({"compose_raw": compose_raw})

    if result.get("error"):
        log.error("Planner failed: %s", result["error"])
        sys.exit(1)

    plan = result["test_plan"]
    print("\n" + "=" * 70)
    print("  STACKTESTER EXPERIMENT PLAN")
    print("=" * 70)
    print(json.dumps(plan, indent=2, ensure_ascii=False))

    # Also write to file for later use
    out_path = Path("resilience_test_plan.json")
    out_path.write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("Plan written to %s", out_path)


if __name__ == "__main__":
    main()
