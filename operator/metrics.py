"""Prometheus metrics for the StackTester Resilience Test Operator."""
from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram, start_http_server

# ── Counters ──────────────────────────────────────────────────

experiments_total = Counter(
    "stacktester_resilience_tests_total",
    "Total resilience tests executed",
    ["name", "fault_type", "target_service", "result"],
)

planner_errors_total = Counter(
    "test_planner_errors_total",
    "Planner failures",
    ["name"],
)

executor_errors_total = Counter(
    "stacktester_executor_errors_total",
    "Per-experiment executor failures",
    ["name", "experiment_id"],
)

# ── Histogram ─────────────────────────────────────────────────

experiment_duration_seconds = Histogram(
    "stacktester_resilience_test_duration_seconds",
    "Wall-clock duration of a single experiment (inject→cleanup)",
    ["name", "fault_type", "target_service"],
    buckets=(1, 5, 10, 30, 60, 120, 300, 600),
)

# ── Gauge ─────────────────────────────────────────────────────

experiment_phase = Gauge(
    "stacktester_resilience_test_phase",
    "Current phase of a ResilienceTest CR (encoded: 0=Pending 1=Planning 2=Executing 3=Analyzing 4=Completed 5=Failed)",
    ["name", "namespace"],
)

PHASE_MAP: dict[str, float] = {
    "Pending": 0,
    "Planning": 1,
    "Executing": 2,
    "Analyzing": 3,
    "Completed": 4,
    "Failed": 5,
}


def set_phase(name: str, namespace: str, phase: str) -> None:
    experiment_phase.labels(name=name, namespace=namespace).set(
        PHASE_MAP.get(phase, -1)
    )


def record_experiment_result(
    cr_name: str,
    fault_type: str,
    target_service: str,
    result_status: str,
    duration_seconds: float,
) -> None:
    experiments_total.labels(
        name=cr_name,
        fault_type=fault_type,
        target_service=target_service,
        result=result_status,
    ).inc()
    experiment_duration_seconds.labels(
        name=cr_name,
        fault_type=fault_type,
        target_service=target_service,
    ).observe(duration_seconds)


def start_metrics_server(port: int = 8000) -> None:
    start_http_server(port)
