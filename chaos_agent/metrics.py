"""Pure metric calculations over three-stage probe observations.

Input format: each stage is a list of *probe cycles*, where a cycle is the dict
returned by ``chaos_agent.probe.probe_service()`` (or the executor's failure
fallback)::

    {"success": bool, "observations": [<request>, ...], ...}

and each *request* is a ``ProbeObservation`` dict (PUT or GET).

Conventions
-----------
* **Requests, not cycles.** Every PUT and GET is one request.
* **Request validity.** A request is counted (success/error rates, counts) only if
  it is a dict whose ``success`` is a bool. Anything else — non-dict cycles,
  non-dict requests, missing/invalid ``success``, or a cycle with no requests
  (e.g. the probe raised before sending anything) — is counted in
  ``malformed_entries`` and excluded from rates rather than guessed at.
* **Latency.** Primary latency stats use ``response_time_ms`` (client-observed,
  end-to-end) of every counted request, *successful or failed*, because a failed
  request's time-to-failure is what the client experienced. Values that are
  missing, non-numeric, NaN/inf or negative are skipped; ``latency_samples`` says
  how many values were used. ``app_latency_ms`` is reported separately and never
  mixed into the client-side stats.
* **P95** uses the *nearest-rank* method: sort ascending, take the value at
  rank ``ceil(0.95 * n)`` (1-based). It always returns an observed value; with
  fewer than 20 samples it equals the maximum.
* **Missing data → None.** Nothing is reported as 0 when it could not be measured.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Iterable, Mapping

from pydantic import BaseModel, Field

STAGES = ("baseline", "during_fault", "recovery")
RECOVERY_LATENCY_FACTOR = 1.5
_ROUND = 2


class RecoveryStatus(str, Enum):
    RECOVERED = "recovered"            # a recovery cycle met the criteria
    NOT_RECOVERED = "not_recovered"    # recovery cycles exist, none met the criteria
    UNDETERMINED = "undetermined"      # not enough data (no baseline, no cleanup time, ...)
    NOT_APPLICABLE = "not_applicable"  # fault injection failed: nothing to recover from


class StageMetrics(BaseModel):
    average_latency_ms: float | None = None
    p95_latency_ms: float | None = None
    max_latency_ms: float | None = None
    average_app_latency_ms: float | None = Field(
        default=None, description="Mean of server-reported latency_ms (separate from client stats)",
    )
    success_rate: float | None = None
    error_rate: float | None = None
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    latency_samples: int = 0
    malformed_entries: int = 0


class ExperimentMetrics(BaseModel):
    baseline: StageMetrics = Field(default_factory=StageMetrics)
    during_fault: StageMetrics = Field(default_factory=StageMetrics)
    recovery: StageMetrics = Field(default_factory=StageMetrics)
    latency_increase_percent: float | None = None
    latency_reduction_percent: float | None = None
    recovery_time_seconds: float | None = None
    recovery_status: RecoveryStatus = RecoveryStatus.UNDETERMINED


# ── small helpers ────────────────────────────────────────────

def _valid_ms(value: Any) -> float | None:
    """Return value as float if it is a finite, non-negative number, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if math.isfinite(v) and v >= 0 else None


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, _ROUND)


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def percentile_nearest_rank(values: Iterable[float], pct: float) -> float | None:
    """Nearest-rank percentile (0 < pct <= 100). Returns None for no values."""
    ordered = sorted(values)
    if not ordered:
        return None
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value)
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def _cycle_requests(cycle: Any) -> list[dict[str, Any]] | None:
    """Valid requests of a cycle, or None if the cycle itself is malformed/empty."""
    if not isinstance(cycle, Mapping):
        return None
    reqs = cycle.get("observations")
    if not isinstance(reqs, list) or not reqs:
        return None
    return [r for r in reqs if isinstance(r, Mapping) and isinstance(r.get("success"), bool)]


def _pct_change(new: float | None, ref: float | None) -> float | None:
    """(new - ref) / ref * 100, or None when either side is missing or ref is 0."""
    if new is None or ref is None or ref == 0:
        return None
    return (new - ref) / ref * 100


# ── public API ───────────────────────────────────────────────

def calculate_stage_metrics(cycles: Any) -> StageMetrics:
    """Compute metrics for one stage (a list of probe cycles)."""
    if not isinstance(cycles, list):
        return StageMetrics(malformed_entries=0 if cycles is None else 1)

    requests: list[Mapping[str, Any]] = []
    malformed = 0
    for cycle in cycles:
        reqs = _cycle_requests(cycle)
        if reqs is None:
            malformed += 1
            continue
        raw = cycle["observations"]
        malformed += len(raw) - len(reqs)
        requests.extend(reqs)

    total = len(requests)
    ok = sum(1 for r in requests if r["success"])
    latencies = [v for r in requests if (v := _valid_ms(r.get("response_time_ms"))) is not None]
    app_lat = [v for r in requests if (v := _valid_ms(r.get("app_latency_ms"))) is not None]

    return StageMetrics(
        average_latency_ms=_round(_mean(latencies)),
        p95_latency_ms=_round(percentile_nearest_rank(latencies, 95)),
        max_latency_ms=_round(max(latencies) if latencies else None),
        average_app_latency_ms=_round(_mean(app_lat)),
        success_rate=_round(ok / total * 100) if total else None,
        error_rate=_round((total - ok) / total * 100) if total else None,
        total_requests=total,
        successful_requests=ok,
        failed_requests=total - ok,
        latency_samples=len(latencies),
        malformed_entries=malformed,
    )


def calculate_recovery_time(
    recovery_cycles: Any,
    baseline_average_ms: float | None,
    cleanup_completed_at: str | None,
    *,
    inject_ok: bool = True,
) -> tuple[float | None, RecoveryStatus]:
    """Seconds from successful cleanup until the first *healthy* recovery cycle completes.

    A cycle is healthy when it contains a PUT and a GET, every request succeeded with
    a valid response_time_ms, and the cycle's mean response time is
    <= RECOVERY_LATENCY_FACTOR x baseline average. A cycle "completes" at
    max(request timestamp + response_time_ms) over its requests.
    """
    if not inject_ok:
        return None, RecoveryStatus.NOT_APPLICABLE
    cleanup_ts = _parse_ts(cleanup_completed_at)
    if cleanup_ts is None or baseline_average_ms is None or baseline_average_ms <= 0:
        return None, RecoveryStatus.UNDETERMINED
    if not isinstance(recovery_cycles, list) or not recovery_cycles:
        return None, RecoveryStatus.UNDETERMINED

    threshold = RECOVERY_LATENCY_FACTOR * baseline_average_ms
    for cycle in recovery_cycles:
        reqs = _cycle_requests(cycle)
        if not reqs or len(reqs) != len(cycle["observations"]):
            continue
        has_put_and_get = {"PUT", "GET"} <= {r.get("method") for r in reqs}
        if not has_put_and_get or not all(r["success"] for r in reqs):
            continue
        times = [_valid_ms(r.get("response_time_ms")) for r in reqs]
        starts = [_parse_ts(r.get("timestamp")) for r in reqs]
        if None in times or None in starts:
            continue
        if sum(times) / len(times) > threshold:
            continue
        completed = max(s + timedelta(milliseconds=t) for s, t in zip(starts, times))
        elapsed = (completed - cleanup_ts).total_seconds()
        if elapsed < 0:  # inconsistent timestamps: don't invent a value
            continue
        return round(elapsed, 3), RecoveryStatus.RECOVERED

    return None, RecoveryStatus.NOT_RECOVERED


def calculate_experiment_metrics(
    observations: Mapping[str, Any] | Any,
    *,
    inject_ok: bool,
    cleanup_completed_at: str | None,
) -> ExperimentMetrics:
    """Compute per-stage metrics plus baseline/during/recovery comparisons."""
    obs = observations if isinstance(observations, Mapping) else {}
    stages = {name: calculate_stage_metrics(obs.get(name, [])) for name in STAGES}
    base, during, rec = (stages[s].average_latency_ms for s in STAGES)

    reduction = None
    if during is not None and rec is not None and during != 0:
        reduction = (during - rec) / during * 100

    recovery_time, recovery_status = calculate_recovery_time(
        obs.get("recovery", []), base, cleanup_completed_at, inject_ok=inject_ok,
    )
    return ExperimentMetrics(
        **stages,
        latency_increase_percent=_round(_pct_change(during, base)),
        latency_reduction_percent=_round(reduction),
        recovery_time_seconds=recovery_time,
        recovery_status=recovery_status,
    )
