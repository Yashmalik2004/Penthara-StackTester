"""LangGraph ExecutorAgent — runs chaos experiments from a ChaosPlan against live toxiproxy sidecars."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from enum import Enum
from typing import Any, TypedDict

import httpx
from langgraph.graph import END, StateGraph
from pydantic import BaseModel, Field
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from chaos_agent.analyzer import analyze_experiment
from chaos_agent.models import ChaosExperiment, ChaosPlan, FaultType

logger = logging.getLogger("chaos_agent.executor")

# ── Default config ───────────────────────────────────────────
DEFAULT_PROXY_API_MAP: dict[str, str] = {
    "redis": "http://localhost:8474",
    "postgres": "http://localhost:8475",
}

DEFAULT_HEALTHCHECK_URL = "http://localhost:8080/health"


# ── Result models ────────────────────────────────────────────

class ServiceStatus(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    FAILED = "failed"


class ExperimentResult(BaseModel):
    experiment_id: str
    target_service: str
    fault_type: str
    status: ServiceStatus
    health_response: dict[str, Any] = Field(default_factory=dict)
    inject_ok: bool = True
    cleanup_ok: bool = True
    error: str | None = None
    started_at: str = ""
    finished_at: str = ""
    actual_duration_seconds: float = 0.0


class ExecutionReport(BaseModel):
    plan_summary: str
    total_experiments: int
    results: list[ExperimentResult]
    overall_status: str = ""


# ── Helpers: toxiproxy HTTP calls ────────────────────────────

def _toxic_name(experiment: ChaosExperiment) -> str:
    return f"chaos-{experiment.experiment_id}"


def _build_toxic_payload(experiment: ChaosExperiment) -> dict[str, Any]:
    """Map ChaosExperiment flat fields → toxiproxy POST /toxics payload."""
    ft = experiment.fault_type
    name = _toxic_name(experiment)

    if ft == FaultType.LATENCY:
        return {
            "name": name,
            "type": "latency",
            "stream": "downstream",
            "toxicity": 1.0,
            "attributes": {
                "latency": experiment.latency_ms or 500,
                "jitter": experiment.jitter_ms or 0,
            },
        }
    if ft == FaultType.BANDWIDTH:
        return {
            "name": name,
            "type": "bandwidth",
            "stream": "downstream",
            "toxicity": 1.0,
            "attributes": {"rate": experiment.rate_kb or 1},
        }
    if ft == FaultType.TIMEOUT:
        return {
            "name": name,
            "type": "timeout",
            "stream": "downstream",
            "toxicity": 1.0,
            "attributes": {"timeout": experiment.timeout_ms or 5000},
        }
    if ft == FaultType.SLICER:
        return {
            "name": name,
            "type": "slicer",
            "stream": "downstream",
            "toxicity": 1.0,
            "attributes": {
                "average_size": experiment.average_size or 10,
                "size_variation": experiment.size_variation or 5,
                "delay": experiment.delay_us or 50000,
            },
        }
    # partition has no toxic payload — handled separately
    return {}


@retry(
    retry=retry_if_exception_type((httpx.HTTPStatusError, httpx.ConnectError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    reraise=True,
)
def _inject_toxic(
    base_url: str,
    proxy_name: str,
    payload: dict[str, Any],
) -> None:
    with httpx.Client(base_url=base_url, timeout=10) as c:
        r = c.post(f"/proxies/{proxy_name}/toxics", json=payload)
        r.raise_for_status()
    logger.info("INJECTED toxic '%s' on %s/%s", payload["name"], base_url, proxy_name)


@retry(
    retry=retry_if_exception_type((httpx.HTTPStatusError, httpx.ConnectError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    reraise=True,
)
def _remove_toxic(base_url: str, proxy_name: str, toxic_name: str) -> None:
    with httpx.Client(base_url=base_url, timeout=10) as c:
        r = c.delete(f"/proxies/{proxy_name}/toxics/{toxic_name}")
        r.raise_for_status()
    logger.info("REMOVED toxic '%s' from %s/%s", toxic_name, base_url, proxy_name)


@retry(
    retry=retry_if_exception_type((httpx.HTTPStatusError, httpx.ConnectError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    reraise=True,
)
def _disable_proxy(base_url: str, proxy_name: str) -> None:
    with httpx.Client(base_url=base_url, timeout=10) as c:
        r = c.post(f"/proxies/{proxy_name}", json={"enabled": False})
        r.raise_for_status()
    logger.info("DISABLED proxy %s/%s (partition)", base_url, proxy_name)


@retry(
    retry=retry_if_exception_type((httpx.HTTPStatusError, httpx.ConnectError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    reraise=True,
)
def _enable_proxy(base_url: str, proxy_name: str) -> None:
    with httpx.Client(base_url=base_url, timeout=10) as c:
        r = c.post(f"/proxies/{proxy_name}", json={"enabled": True})
        r.raise_for_status()
    logger.info("ENABLED proxy %s/%s (partition healed)", base_url, proxy_name)


def _check_health(healthcheck_url: str) -> tuple[ServiceStatus, dict[str, Any]]:
    """Hit the API healthcheck and classify the result."""
    try:
        r = httpx.get(healthcheck_url, timeout=10)
        body = r.json()
        status_str = body.get("status", "")
        if status_str == "healthy":
            return ServiceStatus.HEALTHY, body
        return ServiceStatus.DEGRADED, body
    except httpx.ConnectError:
        return ServiceStatus.FAILED, {"error": "connection refused"}
    except httpx.ReadTimeout:
        return ServiceStatus.FAILED, {"error": "read timeout"}
    except Exception as exc:
        return ServiceStatus.FAILED, {"error": str(exc)}


# ── LangGraph state ──────────────────────────────────────────

class ExecutorState(TypedDict, total=False):
    plan: dict[str, Any]
    proxy_api_map: dict[str, str]
    healthcheck_url: str
    compose_project_dir: str
    experiments: list[dict[str, Any]]
    current_index: int
    results: list[dict[str, Any]]
    analyses: list[dict[str, Any]]
    report: dict[str, Any]
    error: str | None


# ── Node functions ───────────────────────────────────────────

def node_load_plan(state: ExecutorState) -> ExecutorState:
    """Validate plan and build ordered experiment list."""
    logger.info("node: load_plan")
    plan = ChaosPlan(**state["plan"])

    experiment_map = {e.experiment_id: e for e in plan.experiments}
    ordered: list[ChaosExperiment] = []
    for eid in plan.execution_order:
        if eid in experiment_map:
            ordered.append(experiment_map[eid])
        else:
            logger.warning("execution_order references unknown id '%s', skipping", eid)

    logger.info("Loaded %d experiments in execution order", len(ordered))
    return {
        "experiments": [e.model_dump() for e in ordered],
        "current_index": 0,
        "results": [],
    }


def node_execute_experiment(state: ExecutorState) -> ExecutorState:
    """Run one experiment: inject → wait → healthcheck → cleanup."""
    idx = state["current_index"]
    exp_data = state["experiments"][idx]
    exp = ChaosExperiment(**exp_data)
    proxy_api_map: dict[str, str] = state.get("proxy_api_map", DEFAULT_PROXY_API_MAP)
    healthcheck_url: str = state.get("healthcheck_url", DEFAULT_HEALTHCHECK_URL)

    base_url = proxy_api_map.get(exp.target_service)
    if not base_url:
        err = f"No toxiproxy API URL mapped for target '{exp.target_service}'"
        logger.error(err)
        result = ExperimentResult(
            experiment_id=exp.experiment_id,
            target_service=exp.target_service,
            fault_type=exp.fault_type.value,
            status=ServiceStatus.FAILED,
            inject_ok=False,
            error=err,
        )
        results = list(state.get("results", []))
        results.append(result.model_dump())
        return {"results": results, "current_index": idx + 1}

    logger.info(
        "━━━ [%d/%d] %s ━━━ target=%s fault=%s",
        idx + 1, len(state["experiments"]),
        exp.experiment_id, exp.target_service, exp.fault_type.value,
    )

    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    inject_ok = True
    cleanup_ok = True
    error: str | None = None
    is_partition = exp.fault_type == FaultType.PARTITION

    # ── 1. Inject fault ──────────────────────────────────────
    try:
        if is_partition:
            _disable_proxy(base_url, exp.target_service)
        else:
            payload = _build_toxic_payload(exp)
            _inject_toxic(base_url, exp.target_service, payload)
    except Exception as exc:
        inject_ok = False
        error = f"inject failed: {exc}"
        logger.error(error)

    # ── 2. Wait duration ─────────────────────────────────────
    wait_secs = exp.duration_seconds
    logger.info("Waiting %ds for fault to take effect...", wait_secs)
    time.sleep(wait_secs)

    # ── 3. Healthcheck ───────────────────────────────────────
    status, health_body = _check_health(healthcheck_url)
    logger.info("Healthcheck after fault: status=%s  body=%s", status.value, health_body)

    # ── 4. Cleanup ───────────────────────────────────────────
    try:
        if is_partition:
            _enable_proxy(base_url, exp.target_service)
        else:
            _remove_toxic(base_url, exp.target_service, _toxic_name(exp))
    except Exception as exc:
        cleanup_ok = False
        error = (error + "; " if error else "") + f"cleanup failed: {exc}"
        logger.error("cleanup failed: %s", exc)

    finished_at = datetime.now(timezone.utc).isoformat()
    actual_duration = time.monotonic() - t0

    result = ExperimentResult(
        experiment_id=exp.experiment_id,
        target_service=exp.target_service,
        fault_type=exp.fault_type.value,
        status=status,
        health_response=health_body,
        inject_ok=inject_ok,
        cleanup_ok=cleanup_ok,
        error=error,
        started_at=started_at,
        finished_at=finished_at,
        actual_duration_seconds=round(actual_duration, 2),
    )

    results = list(state.get("results", []))
    results.append(result.model_dump())
    logger.info(
        "Result: %s → %s (inject=%s cleanup=%s)",
        exp.experiment_id, status.value, inject_ok, cleanup_ok,
    )
    return {"results": results}


def node_analyze(state: ExecutorState) -> ExecutorState:
    """Collect docker logs, send to LLM for RCA, save markdown report."""
    results = state.get("results", [])
    if not results:
        return {"current_index": state["current_index"] + 1}

    last_result = results[-1]
    idx = state["current_index"]
    exp = ChaosExperiment(**state["experiments"][idx])
    compose_dir = state.get("compose_project_dir")

    logger.info("node: analyze %s", exp.experiment_id)

    try:
        from langchain_openai import ChatOpenAI
        model = ChatOpenAI(model="gpt-4o-mini", temperature=0.3)
        analysis = analyze_experiment(
            experiment=exp,
            result=last_result,
            model=model,
            compose_project_dir=compose_dir,
        )
    except Exception as exc:
        logger.error("Analysis failed for %s: %s", exp.experiment_id, exc)
        analysis = {
            "experiment_id": exp.experiment_id,
            "rca_markdown": f"Analysis failed: {exc}",
            "report_path": "",
        }

    analyses = list(state.get("analyses", []))
    analyses.append(analysis)
    return {"analyses": analyses, "current_index": idx + 1}


def node_summarize(state: ExecutorState) -> ExecutorState:
    """Produce final execution report."""
    logger.info("node: summarize")
    plan = ChaosPlan(**state["plan"])
    results = [ExperimentResult(**r) for r in state["results"]]

    healthy_count = sum(1 for r in results if r.status == ServiceStatus.HEALTHY)
    degraded_count = sum(1 for r in results if r.status == ServiceStatus.DEGRADED)
    failed_count = sum(1 for r in results if r.status == ServiceStatus.FAILED)

    if failed_count > 0:
        overall = f"VULNERABLE — {failed_count} experiment(s) caused failures"
    elif degraded_count > 0:
        overall = f"PARTIALLY RESILIENT — {degraded_count} experiment(s) caused degradation"
    else:
        overall = "RESILIENT — all experiments passed with healthy status"

    report = ExecutionReport(
        plan_summary=plan.summary,
        total_experiments=len(results),
        results=results,
        overall_status=overall,
    )
    return {"report": report.model_dump()}


# ── Conditional edge ─────────────────────────────────────────

def _should_continue(state: ExecutorState) -> str:
    if state["current_index"] < len(state["experiments"]):
        return "execute_experiment"
    return "summarize"


# ── Graph assembly ───────────────────────────────────────────

def build_executor_graph() -> StateGraph:
    """
    Build and compile the ExecutorAgent graph.

    Invoke with:
        result = graph.invoke({
            "plan": <chaos_plan_dict>,
            "proxy_api_map": {"redis": "http://localhost:8474", ...},  # optional
            "healthcheck_url": "http://localhost:8080/health",         # optional
        })
    """
    workflow = StateGraph(ExecutorState)

    workflow.add_node("load_plan", node_load_plan)
    workflow.add_node("execute_experiment", node_execute_experiment)
    workflow.add_node("analyze_experiment", node_analyze)
    workflow.add_node("summarize", node_summarize)

    workflow.set_entry_point("load_plan")
    workflow.add_conditional_edges("load_plan", _should_continue)
    workflow.add_edge("execute_experiment", "analyze_experiment")
    workflow.add_conditional_edges("analyze_experiment", _should_continue)
    workflow.add_edge("summarize", END)

    return workflow.compile()
