"""LangGraph agent that analyzes docker-compose.yml and generates a resilience test plan."""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Mapping, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph

from stacktester.compose_parser import build_dependency_graph, parse_compose
from stacktester.models import ResilienceTestPlan, DependencyGraph, ServiceInfo

logger = logging.getLogger("stacktester.planner")


# ── State ────────────────────────────────────────────────────
class PlannerState(TypedDict, total=False):
    compose_raw: str
    services: dict[str, Any]
    dependency_graph: dict[str, Any]
    graph_summary: str
    test_plan: dict[str, Any]
    error: str | None


# ── Fault semantics & deterministic plan review ──────────────
#
# Facts about how StackTester applies each fault and how the bundled demo API
# reacts. They are given to the planner LLM so hypotheses match reality, and
# review_plan() uses them to append warnings. Neither ever changes plan values.

# Demo API (api/app/config.py) defaults
APP_REDIS_TIMEOUT_MS = 3000
APP_PG_COMMAND_TIMEOUT_MS = 5000
APP_RETRY_ATTEMPTS = 3
APP_CB_FAILURE_THRESHOLD = 3
APP_CB_RECOVERY_SECONDS = 15
# Executor probe payload used for bandwidth experiments (executor default)
BANDWIDTH_PROBE_PAYLOAD_BYTES = 4096
NEGLIGIBLE_ADDED_MS = 50.0

FAULT_SEMANTICS = f"""\
FAULT SEMANTICS IN THIS STACK (expected_impact MUST be consistent with these):
- Every toxic is applied to the DOWNSTREAM stream only (datastore → application \
responses). Requests still reach the datastore.
- latency: each response is delayed by latency_ms ± jitter_ms. Requests are slower \
but succeed unless the delay exceeds the application's client timeout \
(demo API: Redis {APP_REDIS_TIMEOUT_MS} ms, PostgreSQL {APP_PG_COMMAND_TIMEOUT_MS} ms).
- bandwidth: responses are throttled to rate_kb KB/s. It does NOT cause cache misses \
or errors by itself. Impact scales with response size; StackTester's bandwidth probes \
use ~{BANDWIDTH_PROBE_PAYLOAD_BYTES} byte values, so 10 KB/s adds roughly 0.4 s per read.
- timeout: responses stop flowing and the connection is closed after timeout_ms. \
TCP connections still open (it is NOT "connection refused"); requests hang until the \
toxic closes the connection or the application's own timeout fires, whichever is first. \
The demo API retries up to {APP_RETRY_ATTEMPTS} times, and after {APP_CB_FAILURE_THRESHOLD} \
failures its circuit breaker opens and returns HTTP 503 for {APP_CB_RECOVERY_SECONDS} s. \
Expect slow failures, timeouts and 503s.
- partition: the proxy is disabled, so new connections are refused immediately and \
existing ones are closed. Expect fast failures and an open circuit breaker. Rollback \
is re-enabling the proxy.
- After any fault that opens a circuit breaker, recovery takes at least \
{APP_CB_RECOVERY_SECONDS} s (the breaker's recovery timeout), not zero.
- Do not use 0 for latency_ms or timeout_ms: StackTester treats 0 as "unset"."""

_CACHE_MISS_RE = re.compile(r"cache[- ]?miss", re.IGNORECASE)
_REFUSED_RE = re.compile(r"refus", re.IGNORECASE)
_ENABLE_RE = re.compile(r"\benabl", re.IGNORECASE)


def review_plan(plan: Mapping[str, Any]) -> list[str]:
    """Deterministic consistency check of a ResilienceTestPlan dict against FAULT_SEMANTICS.

    Returns warning strings only. It never modifies the plan or its values.
    """
    warnings: list[str] = []
    for exp in plan.get("experiments") or []:
        if not isinstance(exp, Mapping):
            continue
        eid = exp.get("experiment_id", "?")
        ft = str(exp.get("fault_type") or "")
        ft = ft.split(".")[-1].lower()  # tolerate enum reprs
        impact = str(exp.get("expected_impact") or "")
        if ft == "bandwidth":
            rate = exp.get("rate_kb")
            if isinstance(rate, (int, float)) and rate > 0:
                added_ms = BANDWIDTH_PROBE_PAYLOAD_BYTES / (rate * 1024) * 1000
                if added_ms < NEGLIGIBLE_ADDED_MS:
                    warnings.append(
                        f"{eid}: at {rate} KB/s a {BANDWIDTH_PROBE_PAYLOAD_BYTES}-byte probe "
                        f"response gains only ~{added_ms:.0f} ms; impact is likely negligible.")
            if _CACHE_MISS_RE.search(impact):
                warnings.append(f"{eid}: expected_impact mentions cache misses, but a bandwidth "
                                "limit slows responses; it does not cause cache misses.")
        elif ft == "timeout":
            tmo = exp.get("timeout_ms")
            if tmo == 0:
                warnings.append(f"{eid}: timeout_ms=0 is treated as unset (executor default "
                                "5000 ms), not as an indefinite black hole.")
            elif isinstance(tmo, (int, float)) and tmo >= APP_PG_COMMAND_TIMEOUT_MS:
                warnings.append(f"{eid}: timeout_ms={tmo} is at or above the demo API's "
                                f"{APP_PG_COMMAND_TIMEOUT_MS} ms command timeout, so the "
                                "application times out before Toxiproxy closes the connection.")
            if _REFUSED_RE.search(impact):
                warnings.append(f"{eid}: expected_impact mentions refused connections, but a "
                                "timeout toxic accepts connections and stalls responses.")
        elif ft == "partition":
            if not _ENABLE_RE.search(str(exp.get("rollback") or "")):
                warnings.append(f"{eid}: partition is executed by disabling the proxy; its "
                                "rollback is re-enabling the proxy (done automatically).")
        elif ft == "latency" and exp.get("latency_ms") == 0:
            warnings.append(f"{eid}: latency_ms=0 is treated as unset (executor default 500 ms).")
    return warnings


# ── Node functions ───────────────────────────────────────────

def node_parse_compose(state: PlannerState) -> PlannerState:
    """Parse docker-compose YAML into structured service metadata."""
    logger.info("node: parse_compose")
    try:
        services = parse_compose(state["compose_raw"])
        return {"services": {k: v.model_dump() for k, v in services.items()}}
    except Exception as exc:
        return {"error": f"Failed to parse compose file: {exc}"}


def node_build_graph(state: PlannerState) -> PlannerState:
    """Build dependency graph from parsed services."""
    logger.info("node: build_dependency_graph")
    if state.get("error"):
        return {}

    services = {k: ServiceInfo(**v) for k, v in state["services"].items()}
    graph = build_dependency_graph(services)

    summary_lines = [
        f"Services ({len(graph.services)}):",
    ]
    for name, svc in graph.services.items():
        deps = graph.adjacency.get(name, [])
        dependents = graph.reverse_adjacency.get(name, [])
        summary_lines.append(
            f"  - {name} (role={svc.role.value}, image={svc.image or 'build'}, "
            f"deps={deps}, dependents={dependents}, "
            f"healthcheck={svc.has_healthcheck}, ports={svc.ports})"
        )

    summary_lines.append("")
    summary_lines.append("Dependency edges:")
    for edge in graph.edges:
        cond = f" [{edge.condition}]" if edge.condition else ""
        summary_lines.append(f"  {edge.source} → {edge.target}{cond}")

    critical = graph.critical_services()
    summary_lines.append("")
    summary_lines.append(f"Critical services (most dependents first): {critical}")

    summary = "\n".join(summary_lines)
    logger.info("graph summary:\n%s", summary)

    return {
        "dependency_graph": graph.model_dump(),
        "graph_summary": summary,
    }


def _make_generate_plan_node(model: ChatOpenAI):
    """Factory: returns a node function that calls the LLM to produce a resilience test plan."""

    def node_generate_plan(state: PlannerState) -> PlannerState:
        logger.info("node: generate_test_plan (LLM)")
        if state.get("error"):
            return {}

        system_prompt = """\
You are a senior resilience engineer. You are given the dependency graph of a \
microservice ensemble running in Docker Compose with toxiproxy sidecars.

Your task: produce a structured resilience test plan. Follow these rules:

1. Target the REAL upstream services (datastores, caches, queues) via their \
   toxiproxy sidecar — not the application itself.
2. For each target, pick faults that are realistic: latency, partition (full cut), \
   bandwidth throttle, timeout, slicer (packet fragmentation).
3. Order experiments from least to most destructive.
4. Each experiment must have a clear rationale and expected impact.
5. Include rollback instructions.
6. The plan must be executable via toxiproxy — so only target services that have \
   a toxiproxy sidecar in front of them.
7. Look at environment variables to understand which services connect through \
   which toxiproxy sidecars.
8. Use the toxiproxy proxy name (from the sidecar config) as target_service, \
   e.g. "redis" or "postgres" — these are the proxy names, not container names.
9. CRITICAL: Each experiment has typed numeric fields for its fault. You MUST \
   populate the fields that match the fault_type you chose:
   - fault_type="latency"  → set latency_ms (e.g. 500) and jitter_ms (e.g. 100)
   - fault_type="bandwidth" → set rate_kb (e.g. 10)
   - fault_type="timeout"  → set timeout_ms (e.g. 3000)
   - fault_type="slicer"   → set average_size, size_variation, delay_us
   - fault_type="partition" → no extra fields needed
   Choose realistic numeric values. Never leave them null if the fault needs them.
10. Each expected_impact must follow from the fault semantics below; do not claim \
   effects the fault cannot produce.

""" + FAULT_SEMANTICS

        user_msg = (
            f"Here is the dependency graph and service metadata:\n\n"
            f"{state['graph_summary']}\n\n"
            f"Full service details:\n"
            f"{json.dumps(state['services'], indent=2, default=str)}\n\n"
            f"Raw docker-compose.yml:\n```yaml\n{state['compose_raw']}\n```\n\n"
            f"Generate a resilience test plan."
        )

        llm_with_schema = model.with_structured_output(ResilienceTestPlan, method="function_calling")

        plan: ResilienceTestPlan = llm_with_schema.invoke([
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_msg),
        ])

        logger.info("LLM generated plan with %d experiments", plan.total_experiments)
        plan_dict = plan.model_dump()
        review = review_plan(plan_dict)
        if review:
            logger.warning("plan review: %d warning(s)", len(review))
            existing = list(plan_dict.get("warnings") or [])
            plan_dict["warnings"] = existing + [w for w in review if w not in existing]
        return {"test_plan": plan_dict}

    return node_generate_plan


# ── Graph assembly ───────────────────────────────────────────

def build_planner_graph(
    model_name: str = "gpt-4o-mini",
    temperature: float = 0.2,
    openai_api_key: str | None = None,
) -> StateGraph:
    """
    Build and compile the LangGraph planner.

    Returns a compiled graph. Invoke with:
        result = graph.invoke({"compose_raw": "<yaml content>"})
    """
    model_kwargs: dict[str, Any] = {
        "model": model_name,
        "temperature": temperature,
    }
    if openai_api_key:
        model_kwargs["api_key"] = openai_api_key

    model = ChatOpenAI(**model_kwargs)

    workflow = StateGraph(PlannerState)

    workflow.add_node("parse_compose", node_parse_compose)
    workflow.add_node("build_dependency_graph", node_build_graph)
    workflow.add_node("generate_test_plan", _make_generate_plan_node(model))

    workflow.set_entry_point("parse_compose")
    workflow.add_edge("parse_compose", "build_dependency_graph")
    workflow.add_edge("build_dependency_graph", "generate_test_plan")
    workflow.add_edge("generate_test_plan", END)

    return workflow.compile()
