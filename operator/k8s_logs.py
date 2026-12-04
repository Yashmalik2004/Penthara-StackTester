"""Kubernetes-native log collector — replaces docker compose logs for in-cluster use."""
from __future__ import annotations

import logging
from typing import Any

from kubernetes import client as k8s_client
from kubernetes import config as k8s_config

logger = logging.getLogger("stacktester_operator.k8s_logs")


def _get_core_api() -> k8s_client.CoreV1Api:
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()
    return k8s_client.CoreV1Api()


def collect_pod_logs(
    namespace: str,
    label_selector: dict[str, str] | None = None,
    tail_lines: int = 100,
) -> dict[str, str]:
    """Fetch last N log lines from pods matching the label selector.

    Returns {pod_name/container: log_text}.
    """
    api = _get_core_api()
    selector_str = ",".join(f"{k}={v}" for k, v in (label_selector or {}).items())

    logs: dict[str, str] = {}
    try:
        pods = api.list_namespaced_pod(
            namespace=namespace,
            label_selector=selector_str or None,
        )
    except Exception as exc:
        logger.error("Failed to list pods in %s: %s", namespace, exc)
        return {"error": f"Failed to list pods: {exc}"}

    for pod in pods.items:
        pod_name = pod.metadata.name
        containers = [c.name for c in (pod.spec.containers or [])]
        for container in containers:
            key = f"{pod_name}/{container}" if len(containers) > 1 else pod_name
            try:
                log_text = api.read_namespaced_pod_log(
                    name=pod_name,
                    namespace=namespace,
                    container=container,
                    tail_lines=tail_lines,
                )
                logs[key] = log_text or "(empty)"
            except Exception as exc:
                logs[key] = f"(error: {exc})"

    logger.info("Collected logs from %d pod/containers in ns=%s", len(logs), namespace)
    return logs
