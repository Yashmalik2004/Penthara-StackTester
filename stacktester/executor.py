"""Resilience Test Executor (deterministic LangGraph workflow) — runs resilience tests from a ResilienceTestPlan against live toxiproxy sidecars.

The executor never calls an LLM. For each experiment it runs the test, verifies
cleanup, then saves the evidence the Resilience Analysis Agent needs (the result
plus the experiment-window service logs). Analysis is started separately and
only on explicit request (dashboard "Start Analysis" or ``run_executor.py --analyze``).
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, TypedDict

import httpx
from langgraph.graph import END, StateGraph
from pydantic import BaseModel, Field
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from stacktester import evidence as evidence_mod
from stacktester.metrics import (
    ExperimentMetrics,
    calculate_experiment_metrics,
    calculate_stage_metrics,
    is_healthy_recovery_cycle,
)
from stacktester.models import ResilienceTest, ResilienceTestPlan, FaultType
from stacktester.resilience import ResilienceAssessment, assess_resilience
from stacktester.probe import (
    DEFAULT_API_BASE_URL,
    PROBE_ENDPOINTS,
    make_probe_key,
    probe_service,
)

logger = logging.getLogger("stacktester.executor")

# ── Default config ───────────────────────────────────────────
DEFAULT_PROXY_API_MAP: dict[str, str] = {
    "redis": "http://localhost:8474",
    "postgres": "http://localhost:8475",
}

DEFAULT_HEALTHCHECK_URL = "http://localhost:8081/health"

# Three-stage observation settings
BASELINE_PROBE_CYCLES = 3
RECOVERY_PROBE_CYCLES = 3  # minimum number of recovery cycles (kept for comparability)
DURING_FAULT_PROBE_INTERVAL_SECONDS = 2.0

# Recovery observation window (each overridable through ExecutorState)
DEFAULT_RECOVERY_WINDOW_SECONDS = 30.0      # > the demo API's 15s circuit-breaker timeout
DEFAULT_RECOVERY_CONFIRM_CYCLES = 2         # consecutive healthy cycles that end the window
DEFAULT_RECOVERY_PROBE_INTERVAL_SECONDS = 2.0

# Isolation between experiments
DEFAULT_COOLDOWN_SECONDS = 20.0
DEFAULT_PREFLIGHT_TIMEOUT_SECONDS = 30.0
PREFLIGHT_POLL_INTERVAL_SECONDS = 2.0

# Bandwidth experiments: pad probe values so a KB/s limit is observable.
DEFAULT_BANDWIDTH_PROBE_PAYLOAD_BYTES = 4096

# Toxics created by StackTester carry this prefix; cleanup never touches other toxics.
OWNED_TOXIC_PREFIX = "stacktester-"


# ── Result models ────────────────────────────────────────────

class ServiceStatus(str, Enum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    FAILED = "failed"

class StageObservations(BaseModel):
    """Probe results (each a ``probe_service()`` dict) grouped by experiment stage."""
    baseline: list[dict[str, Any]] = Field(default_factory=list)
    during_fault: list[dict[str, Any]] = Field(default_factory=list)
    recovery: list[dict[str, Any]] = Field(default_factory=list)


class ExperimentResult(BaseModel):
    experiment_id: str
    target_service: str
    fault_type: str
    status: ServiceStatus
    health_response: dict[str, Any] = Field(default_factory=dict)
    probe_key: str | None = None
    observations: StageObservations = Field(default_factory=StageObservations)
    inject_ok: bool = True
    cleanup_ok: bool = True
    cleanup_completed_at: str | None = None
    fault_injected_at: str | None = Field(
        default=None, description="When Toxiproxy accepted the fault (absent in older results)",
    )
    metrics: ExperimentMetrics | None = None
    resilience_assessment: ResilienceAssessment | None = Field(
        default=None,
        description="Deterministic resilience score/classification; `status` keeps its health-check meaning",
    )
    error: str | None = None
    started_at: str = ""
    finished_at: str = ""
    actual_duration_seconds: float = 0.0
    # ── Added in methodology 1.1; absent (None) in results recorded earlier ──
    toxic_name: str | None = Field(default=None, description="Name of the injected toxic, if any")
    cleanup_method: str | None = Field(
        default=None, description="normal | forced | reset | failed",
    )
    cleanup_verified: bool | None = Field(
        default=None, description="Toxiproxy state re-read and confirmed clean after cleanup",
    )
    cleanup_errors: list[str] = Field(default_factory=list)
    baseline_health: dict[str, Any] | None = Field(
        default=None, description="Pre-flight health snapshot taken before the baseline stage",
    )
    preflight_warning: str | None = None
    probe_payload_bytes: int | None = None


class ExecutionReport(BaseModel):
    plan_summary: str
    total_experiments: int
    results: list[ExperimentResult]
    overall_status: str = ""
    cleanup_audit: dict[str, Any] | None = Field(
        default=None, description="Final sweep of every Toxiproxy instance after the run",
    )


# ── Helpers: toxiproxy HTTP calls ────────────────────────────

def is_owned_toxic(name: Any) -> bool:
    """True only for toxics created by StackTester (never manual/unrelated ones)."""
    return isinstance(name, str) and name.startswith(OWNED_TOXIC_PREFIX)


def _new_toxic_name(experiment: ResilienceTest) -> str:
    """Unique per injection, so a leftover from a crashed run can never collide."""
    return f"{OWNED_TOXIC_PREFIX}{experiment.experiment_id}-{uuid.uuid4().hex[:8]}"


def _build_toxic_payload(
    experiment: ResilienceTest, toxic_name: str | None = None,
) -> dict[str, Any]:
    """Map ResilienceTest flat fields → toxiproxy POST /toxics payload."""
    ft = experiment.fault_type
    name = toxic_name or _new_toxic_name(experiment)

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


def _get_proxy(base_url: str, proxy_name: str) -> dict[str, Any]:
    """Read one proxy's live state (enabled flag + toxics). Raises on failure."""
    with httpx.Client(base_url=base_url, timeout=5) as c:
        r = c.get(f"/proxies/{proxy_name}")
        r.raise_for_status()
        data = r.json()
    if not isinstance(data, dict):
        raise ValueError(f"unexpected proxy payload from {base_url}")
    return data


def _list_proxies(base_url: str) -> dict[str, Any]:
    """Read every proxy on one Toxiproxy instance. Raises on failure."""
    with httpx.Client(base_url=base_url, timeout=5) as c:
        r = c.get("/proxies")
        r.raise_for_status()
        data = r.json()
    if not isinstance(data, dict):
        raise ValueError(f"unexpected /proxies payload from {base_url}")
    return data


def _reset_toxiproxy(base_url: str) -> None:
    """POST /reset: removes all toxics and re-enables all proxies on the instance."""
    with httpx.Client(base_url=base_url, timeout=10) as c:
        r = c.post("/reset")
        r.raise_for_status()
    logger.warning("RESET toxiproxy instance %s (last-resort cleanup)", base_url)


def _toxics(proxy: Mapping[str, Any]) -> list[str]:
    return [t.get("name") for t in proxy.get("toxics") or [] if isinstance(t, Mapping)]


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


# ── Helpers: three-stage observation ─────────────────────────

def _safe_probe(
    api_base_url: str, target_service: str, key: str, **options: Any,
) -> dict[str, Any]:
    """Run probe_service(); convert any unexpected exception into a failed result.

    ``options`` (deadline, payload_bytes) are forwarded only when set, so the call
    is identical to the original one when they are not used.
    """
    kwargs = {k: v for k, v in options.items() if v is not None}
    try:
        return probe_service(api_base_url, target_service, key, **kwargs)
    except Exception as exc:
        logger.error("probe raised unexpectedly (%s): %s", target_service, exc)
        return {
            "target_service": target_service,
            "key": key,
            "success": False,
            "observations": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def _state_value_or_default(state: Mapping[str, Any], key: str, default: Any) -> Any:
    value = state.get(key)
    return default if value is None else value


def _probe_cycles(
    api_base_url: str, target_service: str, key: str, cycles: int,
    payload_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """Run a fixed number of sequential PUT/GET probe cycles."""
    return [_safe_probe(api_base_url, target_service, key, payload_bytes=payload_bytes)
            for _ in range(cycles)]


def _observe_during_fault(
    api_base_url: str,
    target_service: str,
    key: str,
    duration_seconds: float,
    interval_seconds: float = DURING_FAULT_PROBE_INTERVAL_SECONDS,
    payload_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """Probe every ``interval_seconds`` until ``duration_seconds`` have elapsed.

    Probes are sequential (never overlapping). Sampling slots are measured from the
    start of each probe, so probe time is subtracted from the following sleep; if a
    probe overruns its slot, the next one starts immediately. No new probe starts
    once the deadline is reached, and in-flight requests have their timeouts capped
    at the deadline, so the fault is removed on schedule instead of waiting for
    slow requests to time out.
    """
    results: list[dict[str, Any]] = []
    start = time.monotonic()
    deadline = start + duration_seconds
    next_probe_at = start

    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        if now < next_probe_at:
            time.sleep(min(next_probe_at, deadline) - now)
            continue
        results.append(_safe_probe(api_base_url, target_service, key,
                                   deadline=deadline, payload_bytes=payload_bytes))
        next_probe_at = max(next_probe_at + interval_seconds, time.monotonic())

    logger.info(
        "during_fault: %d probe cycle(s) over %.1fs", len(results), time.monotonic() - start,
    )
    return results


def _observe_recovery(
    api_base_url: str,
    target_service: str,
    key: str,
    baseline_average_ms: float | None,
    *,
    window_seconds: float = DEFAULT_RECOVERY_WINDOW_SECONDS,
    confirm_cycles: int = DEFAULT_RECOVERY_CONFIRM_CYCLES,
    min_cycles: int = RECOVERY_PROBE_CYCLES,
    interval_seconds: float = DEFAULT_RECOVERY_PROBE_INTERVAL_SECONDS,
    payload_bytes: int | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Probe after cleanup until recovery is confirmed or the window elapses.

    Stops once at least ``min_cycles`` have run and the last ``confirm_cycles``
    were healthy (same definition as the recovery-time calculation), or when the
    next probe would start after ``window_seconds``. Without a baseline latency
    health cannot be judged, so it stops after ``min_cycles``.

    Returns (cycles, ended) with ended in {"healthy", "window_elapsed",
    "baseline_unavailable"}.
    """
    logger.info("recovery: observing for up to %.0fs (confirm %d healthy cycle(s))",
                window_seconds, confirm_cycles)
    cycles: list[dict[str, Any]] = []
    start = time.monotonic()
    window_end = start + window_seconds
    consecutive = 0
    while True:
        cycle_start = time.monotonic()
        cycle = _safe_probe(api_base_url, target_service, key, payload_bytes=payload_bytes)
        cycles.append(cycle)
        consecutive = consecutive + 1 if is_healthy_recovery_cycle(cycle, baseline_average_ms) else 0
        if len(cycles) >= min_cycles:
            if baseline_average_ms is None or baseline_average_ms <= 0:
                ended = "baseline_unavailable"
                break
            if consecutive >= max(1, confirm_cycles):
                ended = "healthy"
                break
        next_at = cycle_start + interval_seconds
        if len(cycles) >= min_cycles and next_at >= window_end:
            ended = "window_elapsed"
            break
        wait = next_at - time.monotonic()
        if wait > 0:
            time.sleep(wait)
    logger.info("recovery: %d probe cycle(s) over %.1fs, ended=%s",
                len(cycles), time.monotonic() - start, ended)
    return cycles, ended


def _verify_cleanup(base_url: str, proxy_name: str, is_partition: bool) -> tuple[bool, str | None]:
    """Re-read the proxy: no StackTester toxics left, and enabled after a partition."""
    try:
        proxy = _get_proxy(base_url, proxy_name)
    except Exception as exc:
        return False, f"verification could not read proxy '{proxy_name}': {exc}"
    owned = [n for n in _toxics(proxy) if is_owned_toxic(n)]
    if owned:
        return False, f"StackTester toxic(s) still present on '{proxy_name}': {', '.join(owned)}"
    if is_partition and not proxy.get("enabled", False):
        return False, f"proxy '{proxy_name}' is still disabled"
    return True, None


def _cleanup_fault(
    exp: ResilienceTest, base_url: str, inject_ok: bool, toxic_name: str | None = None,
) -> dict[str, Any]:
    """Remove the fault and verify, escalating only as far as is safe.

    1. normal  — delete this experiment's toxic / re-enable the proxy, then verify.
    2. forced  — delete every *StackTester-owned* toxic on the proxy (re-enable it
                 after a partition), then verify.
    3. reset   — POST /reset on the instance, but only when the instance holds no
                 unrelated (non-StackTester) toxics and no other disabled proxies;
                 otherwise reset is refused and cleanup is reported as failed.

    Returns {"ok", "method", "verified", "errors"}.
    """
    proxy = exp.target_service
    is_partition = exp.fault_type == FaultType.PARTITION
    errors: list[str] = []

    def outcome(ok: bool, method: str) -> dict[str, Any]:
        if ok and method != "normal":
            logger.warning("cleanup succeeded via %s escalation: %s", method, "; ".join(errors))
        elif not ok:
            logger.error("CLEANUP FAILED for %s on %s: %s", exp.experiment_id, base_url,
                         "; ".join(errors))
        return {"ok": ok, "method": method, "verified": ok, "errors": errors}

    # 1. Normal removal
    try:
        if is_partition:
            _enable_proxy(base_url, proxy)
        elif toxic_name:
            _remove_toxic(base_url, proxy, toxic_name)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            logger.info("cleanup: toxic not present%s",
                        " (injection had failed)" if not inject_ok else "")
        else:
            errors.append(f"remove failed: {exc}")
    except Exception as exc:
        errors.append(f"remove failed: {exc}")
    ok, why = _verify_cleanup(base_url, proxy, is_partition)
    if ok:
        return outcome(True, "normal")
    errors.append(why or "verification failed")

    # 2. Forced: StackTester-owned toxics only
    logger.warning("cleanup: escalating to forced removal of StackTester toxics on %s", proxy)
    try:
        state = _get_proxy(base_url, proxy)
        for name in _toxics(state):
            if is_owned_toxic(name):
                _remove_toxic(base_url, proxy, name)
        if is_partition and not state.get("enabled", False):
            _enable_proxy(base_url, proxy)
    except Exception as exc:
        errors.append(f"forced cleanup failed: {exc}")
    ok, why = _verify_cleanup(base_url, proxy, is_partition)
    if ok:
        return outcome(True, "forced")
    errors.append(why or "verification failed")

    # 3. Guarded reset of the whole instance
    try:
        proxies = _list_proxies(base_url)
    except Exception as exc:
        errors.append(f"reset skipped: could not list proxies: {exc}")
        return outcome(False, "failed")
    unrelated = [f"{pname}/{tname}" for pname, pdata in proxies.items()
                 if isinstance(pdata, Mapping)
                 for tname in _toxics(pdata) if not is_owned_toxic(tname)]
    other_disabled = [pname for pname, pdata in proxies.items()
                      if isinstance(pdata, Mapping) and not pdata.get("enabled", True)
                      and not (is_partition and pname == proxy)]
    if unrelated or other_disabled:
        detail = []
        if unrelated:
            detail.append(f"unrelated toxic(s): {', '.join(unrelated)}")
        if other_disabled:
            detail.append(f"proxies not disabled by StackTester: {', '.join(other_disabled)}")
        errors.append("reset refused to protect manual configuration (" + "; ".join(detail)
                      + "). Remove the StackTester fault manually.")
        return outcome(False, "failed")
    try:
        _reset_toxiproxy(base_url)
    except Exception as exc:
        errors.append(f"reset failed: {exc}")
        return outcome(False, "failed")
    ok, why = _verify_cleanup(base_url, proxy, is_partition)
    if ok:
        return outcome(True, "reset")
    errors.append(why or "verification failed after reset")
    return outcome(False, "failed")


def _cb_open(body: Mapping[str, Any]) -> list[str]:
    checks = body.get("checks") if isinstance(body, Mapping) else None
    if not isinstance(checks, Mapping):
        return []
    return [k[3:] for k, v in checks.items()
            if k.startswith("cb_") and isinstance(v, Mapping) and v.get("state") == "open"]


def _readiness_check(healthcheck_url: str) -> tuple[ServiceStatus, dict[str, Any]]:
    """Health check used by the pre-flight gate (separate hook from the fault-time check)."""
    return _check_health(healthcheck_url)


def _preflight(
    healthcheck_url: str,
    *,
    last_cleanup_monotonic: float | None,
    cooldown_seconds: float,
    timeout_seconds: float,
    base_url: str | None = None,
    proxy_name: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Cool down after the previous fault, then wait for the app to be ready.

    Ready = health status "healthy" and no circuit breaker "open" ("half_open" is
    accepted: only real traffic can close it). Leftover StackTester toxics on the
    target proxy are removed. Never blocks the run: on timeout a warning is
    returned and the experiment proceeds.

    Returns (baseline_health snapshot, warning or None).
    """
    cooldown_waited = 0.0
    if last_cleanup_monotonic is not None and cooldown_seconds > 0:
        remaining = cooldown_seconds - (time.monotonic() - last_cleanup_monotonic)
        if remaining > 0:
            logger.info("cooldown: waiting %.1fs before the next experiment", remaining)
            time.sleep(remaining)
            cooldown_waited = remaining

    warnings: list[str] = []
    removed: list[str] = []
    if base_url and proxy_name:
        try:
            for name in _toxics(_get_proxy(base_url, proxy_name)):
                if is_owned_toxic(name):
                    _remove_toxic(base_url, proxy_name, name)
                    removed.append(name)
        except Exception as exc:
            warnings.append(f"could not inspect proxy '{proxy_name}': {exc}")
        if removed:
            logger.warning("preflight: removed leftover StackTester toxic(s): %s", removed)

    logger.info("preflight: waiting for application readiness (up to %.0fs)", timeout_seconds)
    start = time.monotonic()
    while True:
        status, body = _readiness_check(healthcheck_url)
        open_cbs = _cb_open(body)
        ready = status == ServiceStatus.HEALTHY and not open_cbs
        if ready or time.monotonic() - start >= timeout_seconds:
            break
        time.sleep(PREFLIGHT_POLL_INTERVAL_SECONDS)
    waited = time.monotonic() - start
    if not ready:
        reason = f"status={status.value}"
        if open_cbs:
            reason += f", open circuit breaker(s): {', '.join(open_cbs)}"
        warnings.append(f"application not ready after {timeout_seconds:.0f}s ({reason}); "
                        "experiment started anyway")
    logger.info("preflight: ready=%s after %.1fs", ready, waited)
    snapshot = {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "status": status.value,
        "ready": ready,
        "open_circuit_breakers": open_cbs,
        "body": body,
        "cooldown_waited_seconds": round(cooldown_waited, 2),
        "readiness_wait_seconds": round(waited, 2),
        "leftover_toxics_removed": removed,
    }
    warning = "; ".join(warnings) or None
    if warning:
        logger.warning("preflight: %s", warning)
    return snapshot, warning


def _sweep_instances(
    proxy_api_map: Mapping[str, str], partitioned: set[tuple[str, str]],
) -> dict[str, Any]:
    """Final safety sweep over every Toxiproxy instance in the map.

    Removes leftover StackTester-owned toxics and re-enables proxies that this run
    partitioned. Unrelated toxics and other disabled proxies are reported, never
    changed.
    """
    instances: list[dict[str, Any]] = []
    warnings: list[str] = []
    for base_url in sorted(set(proxy_api_map.values())):
        entry: dict[str, Any] = {"url": base_url, "reachable": True, "proxies": []}
        try:
            proxies = _list_proxies(base_url)
        except Exception as exc:
            entry.update(reachable=False, error=str(exc))
            warnings.append(f"{base_url}: unreachable, final state not verified ({exc})")
            instances.append(entry)
            continue
        for pname, pdata in sorted(proxies.items()):
            if not isinstance(pdata, Mapping):
                continue
            names = _toxics(pdata)
            row: dict[str, Any] = {
                "name": pname, "enabled": bool(pdata.get("enabled", False)),
                "removed_toxics": [], "unrelated_toxics": [n for n in names if not is_owned_toxic(n)],
                "reenabled": False, "errors": [],
            }
            for n in names:
                if is_owned_toxic(n):
                    try:
                        _remove_toxic(base_url, pname, n)
                        row["removed_toxics"].append(n)
                    except Exception as exc:
                        row["errors"].append(f"remove {n}: {exc}")
            if not row["enabled"]:
                if (base_url, pname) in partitioned:
                    try:
                        _enable_proxy(base_url, pname)
                        row.update(enabled=True, reenabled=True)
                    except Exception as exc:
                        row["errors"].append(f"enable: {exc}")
                else:
                    warnings.append(f"{base_url}/{pname}: disabled, not by this run (left as is)")
            if row["unrelated_toxics"]:
                warnings.append(f"{base_url}/{pname}: unrelated toxic(s) left untouched: "
                                f"{', '.join(row['unrelated_toxics'])}")
            for e in row["errors"]:
                warnings.append(f"{base_url}/{pname}: {e}")
            entry["proxies"].append(row)
        instances.append(entry)
    fixed = [f"{i['url']}/{p['name']}" for i in instances for p in i["proxies"]
             if p["removed_toxics"] or p["reenabled"]]
    clean = all(i["reachable"] and not any(p["errors"] or (not p["enabled"] and (
        i["url"], p["name"]) in partitioned) for p in i["proxies"]) for i in instances)
    if fixed:
        logger.warning("final sweep: fixed leftover StackTester faults on %s", fixed)
    return {"checked_at": datetime.now(timezone.utc).isoformat(), "clean": clean,
            "fixed": fixed, "warnings": warnings, "instances": instances}


# ── LangGraph state ──────────────────────────────────────────

class ExecutorState(TypedDict, total=False):
    plan: dict[str, Any]
    proxy_api_map: dict[str, str]
    healthcheck_url: str
    api_base_url: str
    compose_project_dir: str
    experiments: list[dict[str, Any]]
    current_index: int
    results: list[dict[str, Any]]
    # Saved per experiment by node_collect_evidence: {experiment_id, logs}
    evidence: list[dict[str, Any]]
    report: dict[str, Any]
    error: str | None
    # Reliability settings (all optional; module defaults apply)
    recovery_window_seconds: float
    recovery_confirm_cycles: int
    recovery_probe_interval_seconds: float
    cooldown_seconds: float
    preflight_timeout_seconds: float
    bandwidth_probe_payload_bytes: int
    # Bookkeeping between nodes
    last_cleanup_monotonic: float | None
    partitioned_proxies: list[list[str]]
    cleanup_audit: dict[str, Any]


# ── Node functions ───────────────────────────────────────────

def node_load_plan(state: ExecutorState) -> ExecutorState:
    """Validate plan and build ordered experiment list."""
    logger.info("node: load_plan")
    plan = ResilienceTestPlan(**state["plan"])

    experiment_map = {e.experiment_id: e for e in plan.experiments}
    ordered: list[ResilienceTest] = []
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
    """Run one experiment.

    preflight (cooldown + readiness) → baseline probes → inject → during-fault
    probes (for duration, capped at the deadline) → healthcheck → verified cleanup
    (always, via finally) → recovery observation window.
    """
    idx = state["current_index"]
    exp_data = state["experiments"][idx]
    exp = ResilienceTest(**exp_data)
    proxy_api_map: dict[str, str] = state.get("proxy_api_map", DEFAULT_PROXY_API_MAP)
    healthcheck_url: str = state.get("healthcheck_url", DEFAULT_HEALTHCHECK_URL)
    api_base_url: str = state.get("api_base_url", DEFAULT_API_BASE_URL)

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
        result.resilience_assessment = assess_resilience(result.model_dump(mode="json"))
        results = list(state.get("results", []))
        results.append(result.model_dump())
        return {"results": results, "current_index": idx + 1}

    logger.info(
        "━━━ [%d/%d] %s ━━━ target=%s fault=%s",
        idx + 1, len(state["experiments"]),
        exp.experiment_id, exp.target_service, exp.fault_type.value,
    )

    # ── 0. Pre-flight: cooldown after the previous fault, readiness gate ──
    baseline_health, preflight_warning = _preflight(
        healthcheck_url,
        last_cleanup_monotonic=state.get("last_cleanup_monotonic"),
        cooldown_seconds=float(_state_value_or_default(
            state, "cooldown_seconds", DEFAULT_COOLDOWN_SECONDS)),
        timeout_seconds=float(_state_value_or_default(
            state, "preflight_timeout_seconds", DEFAULT_PREFLIGHT_TIMEOUT_SECONDS)),
        base_url=base_url,
        proxy_name=exp.target_service,
    )

    payload_bytes: int | None = None
    if exp.fault_type == FaultType.BANDWIDTH:
        payload_bytes = int(_state_value_or_default(
            state, "bandwidth_probe_payload_bytes", DEFAULT_BANDWIDTH_PROBE_PAYLOAD_BYTES)) or None
    recovery_window = float(_state_value_or_default(
        state, "recovery_window_seconds", DEFAULT_RECOVERY_WINDOW_SECONDS))

    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    inject_ok = True
    cleanup_ok = True
    errors: list[str] = []
    is_partition = exp.fault_type == FaultType.PARTITION
    observations = StageObservations()
    status, health_body = ServiceStatus.FAILED, {}
    toxic_name = None if is_partition else _new_toxic_name(exp)
    cleanup: dict[str, Any] = {"ok": False, "method": "failed", "verified": False, "errors": []}
    cleanup_monotonic: float | None = None
    recovery_ended: str | None = None
    fault_injected_at: str | None = None

    probeable = exp.target_service in PROBE_ENDPOINTS
    probe_key = make_probe_key(exp.experiment_id) if probeable else None
    if not probeable:
        logger.info("No probe endpoint for target '%s', skipping probes", exp.target_service)

    # ── 1. Baseline (before any fault) ───────────────────────
    if probe_key:
        observations.baseline = _probe_cycles(
            api_base_url, exp.target_service, probe_key, BASELINE_PROBE_CYCLES,
            payload_bytes=payload_bytes,
        )
        logger.info("baseline: %d probe cycle(s)", len(observations.baseline))

    # ── 2. Inject fault ──────────────────────────────────────
    try:
        if is_partition:
            _disable_proxy(base_url, exp.target_service)
        else:
            payload = _build_toxic_payload(exp, toxic_name)
            _inject_toxic(base_url, exp.target_service, payload)
        fault_injected_at = datetime.now(timezone.utc).isoformat()
    except Exception as exc:
        inject_ok = False
        errors.append(f"inject failed: {exc}")
        logger.error("inject failed: %s", exc)

    # ── 3. During fault → healthcheck; cleanup is always attempted ──
    try:
        if inject_ok:
            logger.info("Fault active for %ds, observing...", exp.duration_seconds)
            try:
                if probe_key:
                    observations.during_fault = _observe_during_fault(
                        api_base_url, exp.target_service, probe_key, exp.duration_seconds,
                        payload_bytes=payload_bytes,
                    )
                else:
                    time.sleep(exp.duration_seconds)
            except Exception as exc:
                errors.append(f"during-fault observation failed: {exc}")
                logger.error("during-fault observation failed: %s", exc)
        else:
            logger.warning("Skipping during-fault observation: fault was not injected")

        status, health_body = _check_health(healthcheck_url)
        logger.info("Healthcheck after fault: status=%s  body=%s", status.value, health_body)
    finally:
        # ── 4. Cleanup ───────────────────────────────────────
        logger.info("cleanup: removing fault and verifying Toxiproxy state")
        cleanup = _cleanup_fault(exp, base_url, inject_ok, toxic_name)
        cleanup_ok = cleanup["ok"]
        if not cleanup_ok:
            errors.append("cleanup failed: " + "; ".join(cleanup["errors"]))
        cleanup_completed_at = (
            datetime.now(timezone.utc).isoformat() if cleanup_ok else None
        )
        cleanup_monotonic = time.monotonic()

    # ── 5. Recovery window (only after cleanup, only if a fault was really active) ──
    if probe_key and inject_ok:
        observations.recovery, recovery_ended = _observe_recovery(
            api_base_url, exp.target_service, probe_key,
            calculate_stage_metrics(observations.baseline).average_latency_ms,
            window_seconds=recovery_window,
            confirm_cycles=int(_state_value_or_default(
                state, "recovery_confirm_cycles", DEFAULT_RECOVERY_CONFIRM_CYCLES)),
            interval_seconds=float(_state_value_or_default(
                state, "recovery_probe_interval_seconds", DEFAULT_RECOVERY_PROBE_INTERVAL_SECONDS)),
            payload_bytes=payload_bytes,
        )
    elif probe_key:
        logger.warning("Skipping recovery observation: fault was not injected")

    # ── 6. Metrics (pure calculation over the three stages) ──
    metrics = calculate_experiment_metrics(
        observations.model_dump(),
        inject_ok=inject_ok,
        cleanup_completed_at=cleanup_completed_at,
        recovery_window_seconds=recovery_window if recovery_ended else None,
        recovery_observation_ended=recovery_ended,
    )

    error = "; ".join(errors) or None
    finished_at = datetime.now(timezone.utc).isoformat()
    actual_duration = time.monotonic() - t0

    result = ExperimentResult(
        experiment_id=exp.experiment_id,
        target_service=exp.target_service,
        fault_type=exp.fault_type.value,
        status=status,
        health_response=health_body,
        probe_key=probe_key,
        observations=observations,
        inject_ok=inject_ok,
        cleanup_ok=cleanup_ok,
        cleanup_completed_at=cleanup_completed_at,
        fault_injected_at=fault_injected_at if inject_ok else None,
        metrics=metrics,
        error=error,
        started_at=started_at,
        finished_at=finished_at,
        actual_duration_seconds=round(actual_duration, 2),
        toxic_name=toxic_name if inject_ok else None,
        cleanup_method=cleanup["method"],
        cleanup_verified=cleanup["verified"],
        cleanup_errors=cleanup["errors"],
        baseline_health=baseline_health,
        preflight_warning=preflight_warning,
        probe_payload_bytes=payload_bytes,
    )
    # ── 7. Resilience assessment (deterministic, after metrics) ──
    result.resilience_assessment = assess_resilience(result.model_dump(mode="json"))

    results = list(state.get("results", []))
    results.append(result.model_dump())
    logger.info(
        "Result: %s → health=%s resilience=%s score=%s (inject=%s cleanup=%s)",
        exp.experiment_id, status.value,
        result.resilience_assessment.classification.value,
        result.resilience_assessment.overall_score, inject_ok, cleanup_ok,
    )
    update: ExecutorState = {"results": results}
    if inject_ok:  # only a real fault needs a cooldown before the next experiment
        update["last_cleanup_monotonic"] = cleanup_monotonic
    if is_partition and inject_ok:
        partitioned_proxies = _state_value_or_default(state, "partitioned_proxies", [])
        update["partitioned_proxies"] = [*partitioned_proxies, [base_url, exp.target_service]]
    return update


def node_collect_evidence(state: ExecutorState) -> ExecutorState:
    """Save the experiment's service logs (read-only ``docker compose logs``) with its result.

    Runs after the experiment's own cleanup and recovery observation. It never calls
    an LLM and never touches Toxiproxy: the saved evidence is what the Resilience
    Analysis Agent later loads when the user explicitly starts an analysis.
    """
    results = state.get("results", [])
    idx = state["current_index"]
    saved = list(state.get("evidence") or [])
    if not results:
        return {"current_index": idx + 1}

    last_result = results[-1]
    experiment_id = last_result.get("experiment_id") or state["experiments"][idx]["experiment_id"]
    logger.info("node: collect_evidence %s", experiment_id)
    try:
        window = evidence_mod.experiment_window(last_result)
        logs = evidence_mod.collect_window_logs(
            window, compose_project_dir=state.get("compose_project_dir"))
        snapshot = evidence_mod.log_evidence_to_dict(logs)
        lines = sum(len(s["lines"]) for s in snapshot["services"].values())
        logger.info("evidence: saved %d log line(s) from %d service(s) for %s",
                    lines, len(snapshot["services"]), experiment_id)
    except Exception as exc:  # evidence collection must never abort the run
        logger.warning("evidence: could not collect logs for %s: %s", experiment_id, exc)
        snapshot = {"version": evidence_mod.SAVED_EVIDENCE_VERSION,
                    "collected_at": datetime.now(timezone.utc).isoformat(),
                    "window": None, "services": {},
                    "limitations": [f"Service logs could not be collected after execution: {exc}"]}
    saved.append({"experiment_id": experiment_id, "logs": snapshot})
    return {"evidence": saved, "current_index": idx + 1}


def node_final_cleanup(state: ExecutorState) -> ExecutorState:
    """Last-resort sweep: no StackTester toxics left, partitioned proxies re-enabled."""
    logger.info("node: final_cleanup (verifying all Toxiproxy instances)")
    partitioned_proxies = _state_value_or_default(state, "partitioned_proxies", [])
    audit = _sweep_instances(
        state.get("proxy_api_map", DEFAULT_PROXY_API_MAP),
        {(u, n) for u, n in partitioned_proxies},
    )
    for w in audit["warnings"]:
        logger.warning("final sweep: %s", w)
    logger.info("final sweep: clean=%s", audit["clean"])
    return {"cleanup_audit": audit}


def node_summarize(state: ExecutorState) -> ExecutorState:
    """Produce final execution report."""
    logger.info("node: summarize")
    plan = ResilienceTestPlan(**state["plan"])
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
        cleanup_audit=state.get("cleanup_audit"),
    )
    return {"report": report.model_dump()}


# ── Conditional edge ─────────────────────────────────────────

def _should_continue(state: ExecutorState) -> str:
    if state["current_index"] < len(state["experiments"]):
        return "execute_experiment"
    return "final_cleanup"


# ── Graph assembly ───────────────────────────────────────────

def build_executor_graph() -> StateGraph:
    """
    Build and compile the ExecutorAgent graph.

    Invoke with:
        result = graph.invoke({
            "plan": <test_plan_dict>,
            "proxy_api_map": {"redis": "http://localhost:8474", ...},  # optional
            "healthcheck_url": "http://localhost:8081/health",         # optional
            "api_base_url": "http://localhost:8081",                   # optional
            # optional reliability settings (defaults in this module):
            "recovery_window_seconds": 30, "cooldown_seconds": 20,
            "preflight_timeout_seconds": 30, "bandwidth_probe_payload_bytes": 4096,
        })
    """
    workflow = StateGraph(ExecutorState)

    workflow.add_node("load_plan", node_load_plan)
    workflow.add_node("execute_experiment", node_execute_experiment)
    workflow.add_node("collect_evidence", node_collect_evidence)
    workflow.add_node("final_cleanup", node_final_cleanup)
    workflow.add_node("summarize", node_summarize)

    workflow.set_entry_point("load_plan")
    workflow.add_conditional_edges("load_plan", _should_continue)
    workflow.add_edge("execute_experiment", "collect_evidence")
    workflow.add_conditional_edges("collect_evidence", _should_continue)
    workflow.add_edge("final_cleanup", "summarize")
    workflow.add_edge("summarize", END)

    return workflow.compile()
