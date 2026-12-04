"""StackTester Resilience Test Kubernetes Operator — kopf handlers.

Reconcile loop:
  CR create → Planning (optional) → Executing → Analyzing → Completed / Failed

Reuses existing stacktester.planner and stacktester.executor LangGraph graphs.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

import kopf
from kubernetes import client as k8s_client
from kubernetes import config as k8s_config

from stacktester.executor import build_executor_graph, is_owned_toxic
from stacktester.models import ResilienceTest, ResilienceTestPlan, FaultType, RiskLevel
from stacktester.planner import build_planner_graph

from metrics import (
    executor_errors_total,
    planner_errors_total,
    record_experiment_result,
    set_phase,
    start_metrics_server,
)
from k8s_logs import collect_pod_logs

logger = logging.getLogger("stacktester_operator")

# ── Startup: launch Prometheus metrics server ─────────────────

METRICS_PORT = 8000


@kopf.on.startup()
def on_startup(settings: kopf.OperatorSettings, **_: Any) -> None:
    settings.posting.level = logging.WARNING
    settings.persistence.finalizer = "resilience.stacktester.io/finalizer"
    start_metrics_server(METRICS_PORT)
    logger.info("Prometheus metrics server started on :%d", METRICS_PORT)


# ── Helpers ───────────────────────────────────────────────────

def _k8s_api() -> k8s_client.CoreV1Api:
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()
    return k8s_client.CoreV1Api()


def _k8s_custom_api() -> k8s_client.CustomObjectsApi:
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()
    return k8s_client.CustomObjectsApi()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _patch_status(
    name: str,
    namespace: str,
    patch: dict[str, Any],
) -> None:
    api = _k8s_custom_api()
    api.patch_namespaced_custom_object_status(
        group="resilience.stacktester.io",
        version="v1alpha1",
        namespace=namespace,
        plural="resiliencetests",
        name=name,
        body={"status": patch},
    )


def _set_condition(
    name: str,
    namespace: str,
    condition_type: str,
    status: str,
    reason: str,
    message: str,
) -> None:
    condition = {
        "type": condition_type,
        "status": status,
        "lastTransitionTime": _now_iso(),
        "reason": reason,
        "message": message,
    }
    _patch_status(name, namespace, {"conditions": [condition]})


def _read_configmap_key(namespace: str, cm_name: str, key: str = "docker-compose.yml") -> str:
    api = _k8s_api()
    cm = api.read_namespaced_config_map(name=cm_name, namespace=namespace)
    if not cm.data or key not in cm.data:
        raise kopf.PermanentError(f"ConfigMap '{cm_name}' has no key '{key}'")
    return cm.data[key]


def _camel_to_snake(d: dict[str, Any]) -> dict[str, Any]:
    """Convert camelCase spec experiment fields to snake_case for Pydantic models."""
    mapping = {
        "experimentId": "experiment_id",
        "targetService": "target_service",
        "faultType": "fault_type",
        "durationSeconds": "duration_seconds",
        "expectedImpact": "expected_impact",
        "riskLevel": "risk_level",
        "latencyMs": "latency_ms",
        "jitterMs": "jitter_ms",
        "rateKb": "rate_kb",
        "timeoutMs": "timeout_ms",
        "averageSize": "average_size",
        "sizeVariation": "size_variation",
        "delayUs": "delay_us",
    }
    return {mapping.get(k, k): v for k, v in d.items()}


def _inline_to_plan(experiments_spec: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a ResilienceTestPlan dict from inline CR experiments (skip planner)."""
    parsed = []
    for raw in experiments_spec:
        snake = _camel_to_snake(raw)
        exp = ResilienceTest(**snake)
        parsed.append(exp)

    plan = ResilienceTestPlan(
        summary="Inline experiments from ResilienceTest CR (planner skipped)",
        total_experiments=len(parsed),
        experiments=parsed,
        execution_order=[e.experiment_id for e in parsed],
    )
    return plan.model_dump()


# ── Main reconcile: on.create ─────────────────────────────────

@kopf.on.create("resilience.stacktester.io", "v1alpha1", "resiliencetests", timeout=600)
def on_create(
    spec: kopf.Spec,
    name: str,
    namespace: str,
    logger: logging.Logger,
    **_: Any,
) -> dict[str, Any]:
    """Full lifecycle: plan → execute → report."""
    cr_name = name
    set_phase(cr_name, namespace, "Pending")
    _patch_status(cr_name, namespace, {
        "phase": "Pending",
        "startedAt": _now_iso(),
    })

    proxy_api_map: dict[str, str] = spec.get("proxyApiMap", {})
    healthcheck_url: str = spec.get("healthcheckUrl", "")
    model_name: str = spec.get("modelName", "gpt-4o-mini")
    dry_run: bool = spec.get("dryRun", False)
    target_ns: str = spec.get("targetNamespace", namespace)
    pod_selector: dict[str, str] = spec.get("targetPodSelector", {})

    plan_dict: dict[str, Any] | None = None

    # ── Phase: Planning ───────────────────────────────────────
    compose_cm = spec.get("composeConfigMapRef")
    inline_experiments = spec.get("experiments")

    if compose_cm:
        logger.info("Phase: Planning (from ConfigMap %s)", compose_cm)
        set_phase(cr_name, namespace, "Planning")
        _patch_status(cr_name, namespace, {"phase": "Planning"})

        try:
            compose_raw = _read_configmap_key(namespace, compose_cm)
            graph = build_planner_graph(model_name=model_name)
            result = graph.invoke({"compose_raw": compose_raw})

            if result.get("error"):
                raise RuntimeError(result["error"])

            plan_dict = result["test_plan"]
            _patch_status(cr_name, namespace, {
                "plan": plan_dict,
                "totalExperiments": plan_dict.get("total_experiments", 0),
            })
            _set_condition(cr_name, namespace, "PlanReady", "True", "PlanGenerated",
                           f"Generated {plan_dict['total_experiments']} experiments")
            logger.info("Plan generated: %d experiments", plan_dict["total_experiments"])

        except Exception as exc:
            planner_errors_total.labels(name=cr_name).inc()
            set_phase(cr_name, namespace, "Failed")
            _patch_status(cr_name, namespace, {
                "phase": "Failed",
                "completedAt": _now_iso(),
            })
            _set_condition(cr_name, namespace, "PlanReady", "False", "PlannerError", str(exc))
            raise kopf.PermanentError(f"Planner failed: {exc}")

    elif inline_experiments:
        logger.info("Phase: Planning (inline %d experiments, planner skipped)", len(inline_experiments))
        set_phase(cr_name, namespace, "Planning")
        _patch_status(cr_name, namespace, {"phase": "Planning"})

        try:
            plan_dict = _inline_to_plan(inline_experiments)
            _patch_status(cr_name, namespace, {
                "plan": plan_dict,
                "totalExperiments": plan_dict["total_experiments"],
            })
            _set_condition(cr_name, namespace, "PlanReady", "True", "InlineExperiments",
                           f"{plan_dict['total_experiments']} inline experiments loaded")
        except Exception as exc:
            planner_errors_total.labels(name=cr_name).inc()
            set_phase(cr_name, namespace, "Failed")
            _patch_status(cr_name, namespace, {"phase": "Failed", "completedAt": _now_iso()})
            raise kopf.PermanentError(f"Invalid inline experiments: {exc}")
    else:
        set_phase(cr_name, namespace, "Failed")
        _patch_status(cr_name, namespace, {"phase": "Failed", "completedAt": _now_iso()})
        raise kopf.PermanentError("spec must have either composeConfigMapRef or experiments")

    # ── Dry-run exit ──────────────────────────────────────────
    if dry_run:
        logger.info("Dry-run mode — skipping execution")
        set_phase(cr_name, namespace, "Completed")
        _patch_status(cr_name, namespace, {
            "phase": "Completed",
            "overallStatus": "DRY_RUN — plan generated, execution skipped",
            "completedAt": _now_iso(),
        })
        return {"plan": plan_dict}

    # ── Phase: Executing ──────────────────────────────────────
    logger.info("Phase: Executing")
    set_phase(cr_name, namespace, "Executing")
    _patch_status(cr_name, namespace, {"phase": "Executing"})

    try:
        executor_graph = build_executor_graph()
        exec_result = executor_graph.invoke({
            "plan": plan_dict,
            "proxy_api_map": proxy_api_map,
            "healthcheck_url": healthcheck_url,
        })

        if exec_result.get("error"):
            raise RuntimeError(exec_result["error"])

    except Exception as exc:
        executor_errors_total.labels(name=cr_name, experiment_id="all").inc()
        set_phase(cr_name, namespace, "Failed")
        _patch_status(cr_name, namespace, {
            "phase": "Failed",
            "completedAt": _now_iso(),
        })
        _set_condition(cr_name, namespace, "ExecutionComplete", "False", "ExecutorError", str(exc))
        raise kopf.PermanentError(f"Executor failed: {exc}")

    report = exec_result.get("report", {})
    results = report.get("results", [])

    # ── Record Prometheus metrics per experiment ──────────────
    for r in results:
        record_experiment_result(
            cr_name=cr_name,
            fault_type=r.get("fault_type", "unknown"),
            target_service=r.get("target_service", "unknown"),
            result_status=r.get("status", "unknown"),
            duration_seconds=r.get("actual_duration_seconds", 0),
        )
        if r.get("error"):
            executor_errors_total.labels(
                name=cr_name,
                experiment_id=r.get("experiment_id", "unknown"),
            ).inc()

    # ── Phase: Completed ──────────────────────────────────────
    overall = report.get("overall_status", "UNKNOWN")
    phase = "Completed"
    set_phase(cr_name, namespace, phase)
    _patch_status(cr_name, namespace, {
        "phase": phase,
        "results": results,
        "overallStatus": overall,
        "totalExperiments": len(results),
        "completedAt": _now_iso(),
    })
    _set_condition(cr_name, namespace, "ExecutionComplete", "True", "Done", overall)

    logger.info("ResilienceTest %s/%s completed: %s", namespace, cr_name, overall)
    return {"overall_status": overall, "total_experiments": len(results)}


# ── on.delete: safety-net cleanup ─────────────────────────────

@kopf.on.delete("resilience.stacktester.io", "v1alpha1", "resiliencetests", optional=True)
def on_delete(
    spec: kopf.Spec,
    name: str,
    namespace: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    """Best-effort cleanup: re-enable any proxies that might still be disabled."""
    import httpx

    proxy_api_map: dict[str, str] = spec.get("proxyApiMap", {})
    for proxy_name, base_url in proxy_api_map.items():
        try:
            with httpx.Client(base_url=base_url, timeout=5) as c:
                r = c.post(f"/proxies/{proxy_name}", json={"enabled": True})
                r.raise_for_status()
            logger.info("Cleanup: re-enabled proxy %s at %s", proxy_name, base_url)
        except Exception as exc:
            logger.warning("Cleanup: could not re-enable %s: %s", proxy_name, exc)

    # Remove lingering toxics
    for proxy_name, base_url in proxy_api_map.items():
        try:
            with httpx.Client(base_url=base_url, timeout=5) as c:
                toxics_resp = c.get(f"/proxies/{proxy_name}/toxics")
                toxics_resp.raise_for_status()
                for toxic in toxics_resp.json():
                    toxic_name = toxic.get("name", "")
                    if is_owned_toxic(toxic_name):
                        c.delete(f"/proxies/{proxy_name}/toxics/{toxic_name}")
                        logger.info("Cleanup: removed toxic %s from %s", toxic_name, proxy_name)
        except Exception as exc:
            logger.warning("Cleanup: could not clean toxics on %s: %s", proxy_name, exc)

    logger.info("ResilienceTest %s/%s deleted, cleanup done", namespace, name)


# ── on.resume: re-reconcile after operator restart ────────────

@kopf.on.resume("resilience.stacktester.io", "v1alpha1", "resiliencetests")
def on_resume(
    status: kopf.Status,
    name: str,
    namespace: str,
    logger: logging.Logger,
    **_: Any,
) -> None:
    """Restore Prometheus gauge state from existing CR status."""
    phase = status.get("phase", "Pending")
    set_phase(name, namespace, phase)
    logger.info("Resumed ResilienceTest %s/%s in phase %s", namespace, name, phase)
