"""Request/response models for the control-plane API.

Agent data (plans, experiment results, metrics, resilience assessments) is
passed through as produced by the ``stacktester`` models; these schemas only
describe the envelope around it.
"""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from stacktester.models import FaultType

# Parameters each fault type requires (mirrors ResilienceTest's typed fields and
# the payload mapping in executor._build_toxic_payload).
FAULT_PARAMETERS: dict[str, list[str]] = {
    FaultType.LATENCY.value: ["latency_ms", "jitter_ms"],
    FaultType.PARTITION.value: [],
    FaultType.BANDWIDTH.value: ["rate_kb"],
    FaultType.TIMEOUT.value: ["timeout_ms"],
    FaultType.SLICER.value: ["average_size", "size_variation", "delay_us"],
}
OPTIONAL_PARAMETERS = {"jitter_ms"}
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}$")


class ComposeInput(BaseModel):
    compose_yaml: str = Field(min_length=1)
    filename: str | None = Field(default=None, max_length=200)


class ExperimentCreate(BaseModel):
    """One manually configured experiment, executed as a single-experiment ResilienceTestPlan."""
    name: str = Field(min_length=1, max_length=80)
    target_service: str
    fault_type: FaultType
    duration_seconds: int = Field(ge=1)
    latency_ms: int | None = Field(default=None, ge=1, le=60_000)
    jitter_ms: int | None = Field(default=None, ge=0, le=60_000)
    rate_kb: int | None = Field(default=None, ge=1, le=1_000_000)
    timeout_ms: int | None = Field(default=None, ge=1, le=600_000)
    average_size: int | None = Field(default=None, ge=1, le=1_000_000)
    size_variation: int | None = Field(default=None, ge=0, le=1_000_000)
    delay_us: int | None = Field(default=None, ge=0, le=10_000_000)
    rationale: str | None = Field(default=None, max_length=1000)
    expected_impact: str | None = Field(default=None, max_length=1000)
    risk_level: Literal["low", "medium", "high"] = "low"

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not _NAME_RE.match(v):
            raise ValueError("use letters, digits, spaces, '.', '_' or '-' (max 80 chars)")
        return v

    @model_validator(mode="after")
    def _required_params(self) -> "ExperimentCreate":
        allowed = FAULT_PARAMETERS[self.fault_type.value]
        for p in allowed:
            if p not in OPTIONAL_PARAMETERS and getattr(self, p) is None:
                raise ValueError(f"'{p}' is required for {self.fault_type.value} faults")
        # Drop parameters that do not belong to this fault type.
        for params in FAULT_PARAMETERS.values():
            for p in params:
                if p not in allowed:
                    setattr(self, p, None)
        return self


class JobView(BaseModel):
    job_id: str
    kind: Literal["planner", "execution", "analysis"]
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    stage: str | None = None
    stages: list[str] | None = None
    progress: float = 0.0
    ref: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    current_experiment: str | None = None
    completed_experiments: int = 0
    total_experiments: int = 0
    log_count: int = 0
    logs: list[str] | None = None


class ExperimentSummary(BaseModel):
    id: str
    run_id: str
    run_name: str | None = None
    source: Literal["dashboard", "legacy"]
    experiment_id: str
    target_service: str
    fault_type: str
    duration_seconds: float | None = None
    actual_duration_seconds: float | None = None
    overall_score: float | None = None
    classification: str | None = None
    health_status: str | None = None
    inject_ok: bool | None = None
    cleanup_ok: bool | None = None
    recovery_time_seconds: float | None = None
    started_at: str | None = None
    finished_at: str | None = None
    rca_status: Literal["completed", "failed", "missing"] = "missing"
    # None for reports generated before RCA validation existed (legacy).
    rca_validation_status: Literal["passed", "passed_with_warnings", "failed"] | None = None


class ExperimentDetail(BaseModel):
    summary: ExperimentSummary
    configuration: dict[str, Any] | None
    result: dict[str, Any]
    rca: dict[str, Any] | None
    run: dict[str, Any]
    can_analyze: bool
    analyze_unavailable_reason: str | None = None


class ReportSummary(BaseModel):
    report_id: str
    kind: Literal["run", "file"]
    title: str
    experiment_id: str | None
    experiment_record_id: str | None
    generated_at: str | None
    missing_sections: list[str] = Field(default_factory=list)
    size_bytes: int


class ReportDetail(ReportSummary):
    markdown: str
    present_sections: list[str] = Field(default_factory=list)
