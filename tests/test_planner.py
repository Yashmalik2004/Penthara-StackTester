"""Tests for the planner's fault-semantics prompt and deterministic plan review."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from stacktester import planner
from stacktester.models import ResilienceTestPlan
from stacktester.planner import FAULT_SEMANTICS, review_plan


def _exp(fault_type: str, **fields: Any) -> dict[str, Any]:
    return {
        "experiment_id": f"exp-{fault_type}", "target_service": "redis",
        "fault_type": fault_type, "duration_seconds": 30, "rationale": "r",
        "expected_impact": "slower responses", "risk_level": "low",
        "rollback": "Re-enable the proxy / remove the toxic", **fields,
    }


def _plan(*exps: dict[str, Any]) -> dict[str, Any]:
    return {"summary": "s", "total_experiments": len(exps), "experiments": list(exps),
            "execution_order": [e["experiment_id"] for e in exps], "warnings": []}


def test_semantics_cover_every_fault_type() -> None:
    for word in ("latency:", "bandwidth:", "timeout:", "partition:", "DOWNSTREAM",
                 "NOT \"connection refused\"", "does NOT cause cache misses"):
        assert word in FAULT_SEMANTICS


def test_clean_plan_has_no_warnings() -> None:
    plan = _plan(_exp("latency", latency_ms=500, jitter_ms=100),
                 _exp("bandwidth", rate_kb=10),
                 _exp("timeout", timeout_ms=3000, expected_impact="requests hang, then 503s"),
                 _exp("partition"))
    assert review_plan(plan) == []


def test_bandwidth_cache_miss_claim_is_flagged() -> None:
    w = review_plan(_plan(_exp("bandwidth", rate_kb=10,
                               expected_impact="Increased cache misses and slower performance")))
    assert len(w) == 1 and "does not cause cache misses" in w[0]


def test_bandwidth_high_rate_is_negligible() -> None:
    w = review_plan(_plan(_exp("bandwidth", rate_kb=1000)))
    assert len(w) == 1 and "negligible" in w[0]


def test_timeout_connection_refused_claim_is_flagged() -> None:
    w = review_plan(_plan(_exp("timeout", timeout_ms=3000,
                               expected_impact="Connections are refused by the database")))
    assert len(w) == 1 and "accepts connections" in w[0]


@pytest.mark.parametrize("tmo,fragment", [(5000, "at or above"), (0, "treated as unset")])
def test_timeout_values_are_flagged(tmo: int, fragment: str) -> None:
    w = review_plan(_plan(_exp("timeout", timeout_ms=tmo)))
    assert len(w) == 1 and fragment in w[0]


def test_partition_rollback_without_reenable_is_flagged() -> None:
    w = review_plan(_plan(_exp("partition", rollback="Remove the partition fault")))
    assert len(w) == 1 and "re-enabling the proxy" in w[0]


def test_review_never_modifies_the_plan() -> None:
    plan = _plan(_exp("bandwidth", rate_kb=10, expected_impact="cache misses"),
                 _exp("timeout", timeout_ms=0))
    before = copy.deepcopy(plan)
    assert review_plan(plan)
    assert plan == before


def test_review_of_the_stored_audited_plan() -> None:
    """The plan reviewed in the executor audit (stored plans are read, never rewritten)."""
    stored = Path("data/plans/plan-20261203T172623-6915dc.json")
    if not stored.exists():
        pytest.skip("audited plan not present in this checkout")
    from stacktester.server.store import PLAN_KEY, normalize_plan_record

    # Written before the terminology migration: read through the compatibility layer.
    plan = normalize_plan_record(json.loads(stored.read_text(encoding="utf-8")))[PLAN_KEY]
    ResilienceTestPlan(**plan)  # still loads with the current models
    warnings = review_plan(plan)
    assert any("exp-redis-bandwidth-01" in w and "cache misses" in w for w in warnings)
    assert any("exp-redis-partition-01" in w for w in warnings)


class _FakeStructured:
    def __init__(self, plan: ResilienceTestPlan) -> None:
        self.plan, self.messages = plan, None

    def invoke(self, messages: list[Any]) -> ResilienceTestPlan:
        self.messages = messages
        return self.plan


class _FakeModel:
    def __init__(self, plan: ResilienceTestPlan) -> None:
        self.structured = _FakeStructured(plan)

    def with_structured_output(self, *a: Any, **k: Any) -> _FakeStructured:
        return self.structured


def test_generate_node_sends_semantics_and_appends_review_warnings() -> None:
    plan = ResilienceTestPlan(**_plan(_exp("bandwidth", rate_kb=10, expected_impact="cache misses")))
    plan.warnings = ["operator note"]
    model = _FakeModel(plan)
    node = planner._make_generate_plan_node(model)  # type: ignore[arg-type]
    out = node({"graph_summary": "g", "services": {}, "compose_raw": "x"})["test_plan"]
    assert FAULT_SEMANTICS in model.structured.messages[0].content
    assert out["warnings"][0] == "operator note"
    assert any("cache misses" in w for w in out["warnings"][1:])
    assert out["experiments"][0]["rate_kb"] == 10 and out["experiments"][0]["expected_impact"] == "cache misses"
