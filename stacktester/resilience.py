"""Deterministic Resilience Assessment Engine.

Scores one experiment from data that is already collected — Phase 3 metrics,
the health-check snapshot and the inject/cleanup flags. No LLM, no network.

SCORING RULES (all thresholds live in the CONFIG section below)
---------------------------------------------------------------
Each dimension scores 0–100, or is *unavailable* (score None + reason).

Availability (40%) — primary signal: during-fault request success rate.
    100% → 100 · ≥95% → 80 · ≥80% → 60 · ≥50% → 30 · <50% → 0.
    Health-check adjustment (snapshot taken while the fault was active):
      healthy → no change · degraded → −10 (application reported impaired
      dependencies) · failed/unreachable → capped at 30 · missing → no change
      plus a warning. Unavailable if there were no during-fault requests.

Performance (30%) — primary signal: metrics.latency_increase_percent
    (average client-side latency, during fault vs baseline).
    ≤10% → 100 · ≤25% → 90 · ≤50% → 75 · ≤100% → 60 · ≤200% → 40 ·
    ≤500% → 20 · >500% → 0. A decrease counts as ≤10%.
    P95 is used only when baseline AND during-fault each have at least
    MIN_P95_SAMPLES latency samples (nearest-rank P95 equals the max below 20
    samples). When reliable, score = 0.7 × average-band + 0.3 × P95-band, so
    average latency stays the primary signal and the two are not separate
    penalties. Max latency and recovery-vs-baseline latency are recorded as
    evidence only (recovery is scored in its own dimension).
    Unavailable when the latency increase cannot be computed.

Recovery (20%) — uses Phase 3 recovery_status / recovery_time_seconds as-is.
    recovered: ≤1s → 100 · ≤5s → 80 · ≤15s → 60 · >15s → 30.
    recovery_timeout → 30 (requests succeed again but latency had not returned
    to baseline before the recovery observation window ended; methodology 1.1).
    not_recovered → 0. undetermined / not_applicable → unavailable.
    Cleanup failure → unavailable (the fault may still be active).

Fault containment (10%) — health-check snapshot per dependency.
    Requires (a) per-dependency health checks and (b) measurable impact on
    the target (error rate > 0, latency increase > 10%, or failing target
    check). Otherwise unavailable. Unrelated dependency is "impacted" if its
    check is not "ok" or its circuit breaker is open.
    No unrelated impact → 100 · one impacted → 50 · two or more → 0.
    (1.1) A dependency already impaired in the pre-flight ``baseline_health``
    snapshot is marked pre-existing and not counted as impact of this fault.
    Only the target's request path is probed, so a 100 is always reported
    with a limited-evidence note.

OVERALL SCORE
    Weighted mean over *available* dimensions, re-normalised by the sum of
    their weights (identical to the fixed formula when all four are present).

CLASSIFICATION (evaluated in this order)
    1. inject_ok false                         → NOT_APPLICABLE, no score.
    2. availability or performance unavailable → INCONCLUSIVE, no overall score.
    3. score ≥85 RESILIENT · ≥60 PARTIALLY_RESILIENT · else NON_RESILIENT.
    4. Overrides:
       - during-fault success rate == 0% (complete outage) → NON_RESILIENT.
       - RESILIENT is downgraded to PARTIALLY_RESILIENT when: recovery status
         is not "recovered" (incl. recovery_timeout / not_recovered / undetermined), cleanup
         failed, or the during-fault success rate is below 50%.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

from pydantic import BaseModel, Field

# ── CONFIG (single source of truth for weights and thresholds) ──────────────

# 1.1: recovery_timeout status, pre-existing impairment excluded from containment.
# Results without the new fields score exactly as under 1.0.
METHODOLOGY_VERSION = "1.1"

WEIGHTS: dict[str, float] = {
    "availability": 0.40,
    "performance": 0.30,
    "recovery": 0.20,
    "containment": 0.10,
}
REQUIRED_DIMENSIONS = ("availability", "performance")

# (minimum success rate %, score) — first match wins
AVAILABILITY_BANDS: list[tuple[float, float]] = [
    (100.0, 100), (95.0, 80), (80.0, 60), (50.0, 30), (0.0, 0),
]
HEALTH_DEGRADED_PENALTY = 10.0
HEALTH_FAILED_CAP = 30.0

# (maximum latency increase %, score) — first match wins
PERFORMANCE_BANDS: list[tuple[float, float]] = [
    (10, 100), (25, 90), (50, 75), (100, 60), (200, 40), (500, 20), (math.inf, 0),
]
MIN_P95_SAMPLES = 20
AVG_WEIGHT_WITH_P95 = 0.7
P95_WEIGHT = 0.3

# (maximum recovery seconds, score) — first match wins
RECOVERY_BANDS: list[tuple[float, float]] = [(1, 100), (5, 80), (15, 60), (math.inf, 30)]
RECOVERY_TIMEOUT_SCORE = 30.0  # same as the slowest recovered band

CONTAINMENT_SCORES = {0: 100.0, 1: 50.0}  # impacted unrelated deps → score; ≥2 → 0
TARGET_IMPACT_LATENCY_PERCENT = 10.0
KNOWN_DEPENDENCIES = ("redis", "postgres")

THRESHOLDS: list[tuple[float, str]] = [(85.0, "RESILIENT"), (60.0, "PARTIALLY_RESILIENT")]
RESILIENT_MIN_SUCCESS_RATE = 50.0


# ── Models ───────────────────────────────────────────────────────────────────

class ResilienceClassification(str, Enum):
    RESILIENT = "RESILIENT"
    PARTIALLY_RESILIENT = "PARTIALLY_RESILIENT"
    NON_RESILIENT = "NON_RESILIENT"
    INCONCLUSIVE = "INCONCLUSIVE"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class DimensionAssessment(BaseModel):
    name: str
    score: float | None = Field(default=None, ge=0, le=100)
    weight: float
    available: bool = False
    reason_unavailable: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class ResilienceAssessment(BaseModel):
    overall_score: float | None = Field(default=None, ge=0, le=100)
    classification: ResilienceClassification
    availability_score: float | None = Field(default=None, ge=0, le=100)
    performance_score: float | None = Field(default=None, ge=0, le=100)
    recovery_score: float | None = Field(default=None, ge=0, le=100)
    containment_score: float | None = Field(default=None, ge=0, le=100)
    dimension_evidence: dict[str, DimensionAssessment] = Field(default_factory=dict)
    weights: dict[str, float] = Field(default_factory=lambda: dict(WEIGHTS))
    overrides_applied: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    health_check_status: str | None = Field(
        default=None, description="Original health-check status, preserved unchanged",
    )
    methodology_version: str = METHODOLOGY_VERSION
    assessment_timestamp: str = ""


# ── Helpers ──────────────────────────────────────────────────────────────────

def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if math.isfinite(v) else None


def _plain(value: Any) -> Any:
    return value.value if isinstance(value, Enum) else value


def _band_min(value: float, bands: list[tuple[float, float]]) -> float:
    for minimum, score in bands:
        if value >= minimum:
            return score
    return bands[-1][1]


def _band_max(value: float, bands: list[tuple[float, float]]) -> float:
    for maximum, score in bands:
        if value <= maximum:
            return score
    return bands[-1][1]


def _stage(metrics: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    stage = metrics.get(name)
    return stage if isinstance(stage, Mapping) else {}


def _unavailable(name: str, reason: str, **evidence: Any) -> DimensionAssessment:
    return DimensionAssessment(name=name, weight=WEIGHTS[name], available=False,
                               reason_unavailable=reason, evidence=evidence)


def _health_checks(health: Mapping[str, Any]) -> Mapping[str, Any]:
    checks = health.get("checks")
    return checks if isinstance(checks, Mapping) else {}


# ── Dimension scorers ────────────────────────────────────────────────────────

def score_availability(metrics: Mapping[str, Any], health_status: str | None,
                       health: Mapping[str, Any]) -> DimensionAssessment:
    during = _stage(metrics, "during_fault")
    rate = _num(during.get("success_rate"))
    total = during.get("total_requests") or 0
    if rate is None or not total:
        return _unavailable("availability", "No during-fault probe requests were recorded.",
                            during_fault_total_requests=total)

    base = _band_min(rate, AVAILABILITY_BANDS)
    score, notes = base, []
    if health_status == "healthy":
        notes.append("Health check healthy during fault: no adjustment.")
    elif health_status == "degraded":
        score = max(0.0, base - HEALTH_DEGRADED_PENALTY)
        notes.append(f"Health check degraded during fault: -{HEALTH_DEGRADED_PENALTY:g} points.")
    elif health_status == "failed":
        score = min(base, HEALTH_FAILED_CAP)
        notes.append(f"Health endpoint failed/unreachable: capped at {HEALTH_FAILED_CAP:g}.")
    else:
        notes.append("Health-check status missing: no adjustment applied.")

    return DimensionAssessment(
        name="availability", score=score, weight=WEIGHTS["availability"], available=True,
        evidence={
            "during_fault_success_rate": rate,
            "during_fault_error_rate": _num(during.get("error_rate")),
            "during_fault_total_requests": total,
            "during_fault_failed_requests": during.get("failed_requests"),
            "band_score": base,
            "health_check_status": health_status,
            "health_error": health.get("error"),
        },
        notes=notes,
    )


def score_performance(metrics: Mapping[str, Any]) -> DimensionAssessment:
    base, during, rec = (_stage(metrics, s) for s in ("baseline", "during_fault", "recovery"))
    increase = _num(metrics.get("latency_increase_percent"))
    evidence: dict[str, Any] = {
        "baseline_average_latency_ms": _num(base.get("average_latency_ms")),
        "during_fault_average_latency_ms": _num(during.get("average_latency_ms")),
        "recovery_average_latency_ms": _num(rec.get("average_latency_ms")),
        "latency_increase_percent": increase,
        "latency_reduction_percent": _num(metrics.get("latency_reduction_percent")),
        "baseline_max_latency_ms": _num(base.get("max_latency_ms")),
        "during_fault_max_latency_ms": _num(during.get("max_latency_ms")),
        "baseline_latency_samples": base.get("latency_samples", 0),
        "during_fault_latency_samples": during.get("latency_samples", 0),
    }
    if increase is None:
        if evidence["baseline_average_latency_ms"] in (None, 0.0):
            reason = "Baseline average latency is missing or zero; latency increase cannot be computed."
        else:
            reason = "During-fault average latency is missing; latency increase cannot be computed."
        return _unavailable("performance", reason, **evidence)

    avg_score = _band_max(max(increase, 0.0), PERFORMANCE_BANDS)
    evidence["average_band_score"] = avg_score
    notes = ["Average latency increase is the primary performance signal."]

    b_p95, d_p95 = _num(base.get("p95_latency_ms")), _num(during.get("p95_latency_ms"))
    n_b, n_d = evidence["baseline_latency_samples"] or 0, evidence["during_fault_latency_samples"] or 0
    score = avg_score
    if n_b >= MIN_P95_SAMPLES and n_d >= MIN_P95_SAMPLES and b_p95 and d_p95 is not None:
        p95_increase = (d_p95 - b_p95) / b_p95 * 100
        p95_score = _band_max(max(p95_increase, 0.0), PERFORMANCE_BANDS)
        score = AVG_WEIGHT_WITH_P95 * avg_score + P95_WEIGHT * p95_score
        evidence.update(p95_used=True, p95_increase_percent=round(p95_increase, 2),
                        p95_band_score=p95_score)
        notes.append(f"P95 included ({AVG_WEIGHT_WITH_P95:g} avg + {P95_WEIGHT:g} P95).")
    else:
        evidence["p95_used"] = False
        notes.append(
            f"P95 not used: needs >= {MIN_P95_SAMPLES} latency samples per stage "
            f"(baseline {n_b}, during fault {n_d}); with fewer samples P95 equals the maximum."
        )

    b_avg, r_avg = evidence["baseline_average_latency_ms"], evidence["recovery_average_latency_ms"]
    if b_avg and r_avg is not None:
        evidence["recovery_to_baseline_ratio"] = round(r_avg / b_avg, 3)

    return DimensionAssessment(name="performance", score=round(score, 2),
                               weight=WEIGHTS["performance"], available=True,
                               evidence=evidence, notes=notes)


def score_recovery(metrics: Mapping[str, Any], cleanup_ok: bool) -> DimensionAssessment:
    status = _plain(metrics.get("recovery_status"))
    rtime = _num(metrics.get("recovery_time_seconds"))
    evidence: dict[str, Any] = {"recovery_status": status, "recovery_time_seconds": rtime,
                                "cleanup_ok": cleanup_ok}
    for key in ("recovery_window_seconds", "recovery_cycles_observed", "recovery_observation_ended"):
        if metrics.get(key) is not None:
            evidence[key] = metrics.get(key)
    if not cleanup_ok:
        return _unavailable("recovery",
                            "Fault cleanup failed; the fault may still be active, so recovery "
                            "cannot be concluded.", **evidence)
    if status == "recovered":
        if rtime is None:
            return _unavailable("recovery", "Recovered but no recovery time was measured.", **evidence)
        return DimensionAssessment(name="recovery", score=_band_max(rtime, RECOVERY_BANDS),
                                   weight=WEIGHTS["recovery"], available=True, evidence=evidence,
                                   notes=["Uses the Phase 3 recovery calculation unchanged."])
    if status == "recovery_timeout":
        return DimensionAssessment(
            name="recovery", score=RECOVERY_TIMEOUT_SCORE, weight=WEIGHTS["recovery"],
            available=True, evidence=evidence,
            notes=["Requests succeeded again, but latency had not returned to within the "
                   "recovery threshold of baseline before the observation window ended."])
    if status == "not_recovered":
        notes = ["No recovery cycle met the Phase 3 recovery criteria."]
        if metrics.get("recovery_window_seconds") is not None:
            notes.append("Requests were still failing at the end of the recovery window.")
        return DimensionAssessment(name="recovery", score=0.0, weight=WEIGHTS["recovery"],
                                   available=True, evidence=evidence, notes=notes)
    return _unavailable("recovery", f"Recovery status is '{status or 'missing'}'.", **evidence)


def _impaired(checks: Mapping[str, Any], dep: str) -> tuple[bool, str | None]:
    cb = checks.get(f"cb_{dep}")
    cb_state = cb.get("state") if isinstance(cb, Mapping) else None
    return checks.get(dep) != "ok" or cb_state == "open", cb_state


def score_containment(metrics: Mapping[str, Any], target: str,
                      health: Mapping[str, Any],
                      baseline_health: Mapping[str, Any] | None = None) -> DimensionAssessment:
    checks = _health_checks(health)
    pre_body = baseline_health.get("body") if isinstance(baseline_health, Mapping) else None
    pre_checks = _health_checks(pre_body) if isinstance(pre_body, Mapping) else {}
    deps = [d for d in KNOWN_DEPENDENCIES if d in checks]
    if target not in deps or len(deps) < 2:
        return _unavailable("containment",
                            "Per-dependency health checks for the target and at least one "
                            "unrelated dependency are not available.",
                            dependencies_checked=deps)

    during = _stage(metrics, "during_fault")
    error_rate = _num(during.get("error_rate")) or 0.0
    increase = _num(metrics.get("latency_increase_percent"))
    target_check_ok = checks.get(target) == "ok"
    target_impacted = (error_rate > 0 or (increase is not None and increase > TARGET_IMPACT_LATENCY_PERCENT)
                       or not target_check_ok)
    evidence: dict[str, Any] = {
        "target": target,
        "target_health_check": checks.get(target),
        "target_impact_observed": target_impacted,
    }
    if not target_impacted:
        return _unavailable("containment",
                            "No measurable impact on the target was observed; containment "
                            "cannot be evaluated.", **evidence)

    unrelated: dict[str, dict[str, Any]] = {}
    for dep in deps:
        if dep == target:
            continue
        impaired, cb_state = _impaired(checks, dep)
        row: dict[str, Any] = {
            "health_check": checks.get(dep),
            "circuit_breaker_state": cb_state,
            "impacted": impaired,
        }
        if impaired and dep in pre_checks and _impaired(pre_checks, dep)[0]:
            row["impacted"] = False
            row["pre_existing"] = True
        unrelated[dep] = row
    impacted = sum(1 for d in unrelated.values() if d["impacted"])
    evidence["unrelated_dependencies"] = unrelated
    score = CONTAINMENT_SCORES.get(impacted, 0.0)
    notes = ["Based on a single health-check snapshot taken during the fault; request paths "
             "through unrelated dependencies were not probed, so containment evidence is limited."]
    pre_existing = [d for d, row in unrelated.items() if row.get("pre_existing")]
    if pre_existing:
        notes.append("Impairment of " + ", ".join(pre_existing) + " was already present in the "
                     "pre-flight health snapshot, so it is not attributed to this fault.")
    return DimensionAssessment(name="containment", score=score, weight=WEIGHTS["containment"],
                               available=True, evidence=evidence, notes=notes)


# ── Public API ───────────────────────────────────────────────────────────────

def classify(score: float) -> ResilienceClassification:
    for minimum, label in THRESHOLDS:
        if score >= minimum:
            return ResilienceClassification(label)
    return ResilienceClassification.NON_RESILIENT


def assess_resilience(result: Mapping[str, Any]) -> ResilienceAssessment:
    """Assess one experiment from an ExperimentResult dict (JSON or python dump)."""
    now = datetime.now(timezone.utc).isoformat()
    metrics = result.get("metrics") if isinstance(result.get("metrics"), Mapping) else {}
    health = result.get("health_response") if isinstance(result.get("health_response"), Mapping) else {}
    health_status = _plain(result.get("status"))
    health_status = health_status if isinstance(health_status, str) else None
    inject_ok = bool(result.get("inject_ok", False))
    cleanup_ok = bool(result.get("cleanup_ok", False))
    target = str(result.get("target_service", ""))
    baseline_health = result.get("baseline_health")
    baseline_health = baseline_health if isinstance(baseline_health, Mapping) else None
    warnings: list[str] = []

    if not cleanup_ok:
        warnings.append("CLEANUP FAILED: the injected fault may still be active. Verify the "
                        "Toxiproxy state before running further experiments.")

    if not inject_ok:
        reason = "Fault injection failed; no fault was active, so resilience was not assessed."
        dims = {name: _unavailable(name, reason) for name in WEIGHTS}
        return ResilienceAssessment(
            classification=ResilienceClassification.NOT_APPLICABLE,
            dimension_evidence=dims, warnings=[reason, *warnings],
            health_check_status=health_status, assessment_timestamp=now,
        )

    if not metrics:
        warnings.append("Experiment metrics are missing.")
    if not health:
        warnings.append("Health-check information is missing.")
    malformed = sum((_stage(metrics, s).get("malformed_entries") or 0)
                    for s in ("baseline", "during_fault", "recovery"))
    if malformed:
        warnings.append(f"{malformed} malformed probe entries were excluded from metrics.")
    truncated = sum((_stage(metrics, s).get("truncated_requests") or 0)
                    for s in ("baseline", "during_fault", "recovery"))
    if truncated:
        warnings.append(f"{truncated} request(s) were cut short at the fault deadline and "
                        "excluded from metrics.")
    if result.get("preflight_warning"):
        warnings.append(f"Pre-flight: {result.get('preflight_warning')}")
    if cleanup_ok and result.get("cleanup_method") in ("forced", "reset"):
        warnings.append(f"Cleanup needed '{result.get('cleanup_method')}' escalation; "
                        "normal toxic removal failed.")

    dims = {
        "availability": score_availability(metrics, health_status, health),
        "performance": score_performance(metrics),
        "recovery": score_recovery(metrics, cleanup_ok),
        "containment": score_containment(metrics, target, health, baseline_health),
    }
    for d in dims.values():
        if not d.available:
            warnings.append(f"{d.name.capitalize()} unavailable: {d.reason_unavailable}")

    scores = {name: d.score for name, d in dims.items()}
    missing_required = [n for n in REQUIRED_DIMENSIONS if not dims[n].available]
    overrides: list[str] = []

    if missing_required:
        overall = None
        classification = ResilienceClassification.INCONCLUSIVE
        overrides.append(f"INCONCLUSIVE: required dimension(s) unavailable: {', '.join(missing_required)}.")
    else:
        avail = [d for d in dims.values() if d.available]
        total_w = sum(d.weight for d in avail)
        overall = round(sum(d.score * d.weight for d in avail) / total_w, 2)
        if total_w < 1.0:
            warnings.append(
                f"Overall score re-normalised over available dimensions (weight {total_w:.2f} of 1.00)."
            )
        classification = classify(overall)

        rate = _num(_stage(metrics, "during_fault").get("success_rate"))
        rstatus = _plain(metrics.get("recovery_status"))
        if rate == 0.0 and classification != ResilienceClassification.NON_RESILIENT:
            classification = ResilienceClassification.NON_RESILIENT
            overrides.append("NON_RESILIENT: complete outage (0% during-fault success rate).")
        if classification == ResilienceClassification.RESILIENT:
            reasons = []
            if rstatus != "recovered":
                reasons.append(f"recovery status is '{rstatus}'")
            if not cleanup_ok:
                reasons.append("fault cleanup failed")
            if rate is not None and rate < RESILIENT_MIN_SUCCESS_RATE:
                reasons.append(f"during-fault success rate {rate:g}% < {RESILIENT_MIN_SUCCESS_RATE:g}%")
            if reasons:
                classification = ResilienceClassification.PARTIALLY_RESILIENT
                overrides.append("Capped at PARTIALLY_RESILIENT: " + "; ".join(reasons) + ".")

    return ResilienceAssessment(
        overall_score=overall,
        classification=classification,
        availability_score=scores["availability"],
        performance_score=scores["performance"],
        recovery_score=scores["recovery"],
        containment_score=scores["containment"],
        dimension_evidence=dims,
        overrides_applied=overrides,
        warnings=warnings,
        health_check_status=health_status,
        assessment_timestamp=now,
    )
