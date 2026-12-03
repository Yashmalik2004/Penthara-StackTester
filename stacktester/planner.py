"""LangGraph agent that analyzes docker-compose.yml and generates a chaos experiment plan."""
from __future__ import annotations

import json
import logging
from typing import Any, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph

from stacktester.compose_parser import build_dependency_graph, parse_compose
from stacktester.models import ChaosPlan, DependencyGraph, ServiceInfo

logger = logging.getLogger("stacktester.planner")


# ── State ────────────────────────────────────────────────────
class PlannerState(TypedDict, total=False):
    compose_raw: str
    services: dict[str, Any]
    dependency_graph: dict[str, Any]
    graph_summary: str
    chaos_plan: dict[str, Any]
    error: str | None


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
    """Factory: returns a node function that calls the LLM to produce a chaos plan."""

    def node_generate_plan(state: PlannerState) -> PlannerState:
        logger.info("node: generate_chaos_plan (LLM)")
        if state.get("error"):
            return {}

        system_prompt = """\
You are a senior chaos engineer. You are given the dependency graph of a \
microservice ensemble running in Docker Compose with toxiproxy sidecars.

Your task: produce a structured chaos experiment plan. Follow these rules:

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
   Choose realistic numeric values. Never leave them null if the fault needs them."""

        user_msg = (
            f"Here is the dependency graph and service metadata:\n\n"
            f"{state['graph_summary']}\n\n"
            f"Full service details:\n"
            f"{json.dumps(state['services'], indent=2, default=str)}\n\n"
            f"Raw docker-compose.yml:\n```yaml\n{state['compose_raw']}\n```\n\n"
            f"Generate a chaos experiment plan."
        )

        llm_with_schema = model.with_structured_output(ChaosPlan, method="function_calling")

        plan: ChaosPlan = llm_with_schema.invoke([
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_msg),
        ])

        logger.info("LLM generated plan with %d experiments", plan.total_experiments)
        return {"chaos_plan": plan.model_dump()}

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
    workflow.add_node("generate_chaos_plan", _make_generate_plan_node(model))

    workflow.set_entry_point("parse_compose")
    workflow.add_edge("parse_compose", "build_dependency_graph")
    workflow.add_edge("build_dependency_graph", "generate_chaos_plan")
    workflow.add_edge("generate_chaos_plan", END)

    return workflow.compile()
