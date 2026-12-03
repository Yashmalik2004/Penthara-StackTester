"""AnalyzerAgent — collects docker logs after each experiment, sends to LLM for RCA, saves markdown report."""
from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from chaos_agent.models import ChaosExperiment

logger = logging.getLogger("chaos_agent.analyzer")

COMPOSE_SERVICES = ["api", "redis", "postgres", "toxiproxy-redis", "toxiproxy-db"]

REPORTS_DIR = Path("reports")


RCA_SYSTEM_PROMPT = """\
You are a Senior Site Reliability Engineer (SRE) performing
Root Cause Analysis on a chaos engineering experiment.

You will receive:
1. Experiment details (fault type, target service, parameters).
2. Observed execution results and health-check responses.
3. Docker logs from the API, Redis, PostgreSQL, and Toxiproxy services.

Your task is to produce a technically accurate, evidence-based RCA report.

IMPORTANT ANALYSIS RULES:

1. Separate directly observed facts from inferred causes.
2. Never invent errors, metrics, events, or log messages.
3. Never claim connection pool exhaustion unless logs or metrics
   explicitly support it.
4. Do not assume that every closed connection indicates
   connection pool exhaustion.
5. Identify the injected fault and explain its observed impact.
6. Reference actual error messages and log evidence whenever possible.
7. Recommendations must address the observed failure.
8. Do not recommend increasing timeouts automatically.
   Evaluate the evidence before suggesting configuration changes.
9. If evidence is insufficient to confirm a root cause,
   explicitly state that it cannot be confirmed.
10. Distinguish between confirmed root causes and possible
    contributing factors.

Write the report in professional technical English.

Use this exact Markdown structure:

## 1. Experiment Summary
Briefly describe the experiment, injected fault, target service,
and overall outcome.

## 2. Injected Fault
Describe the fault type and its parameters.

## 3. Observed Symptoms
List the failures and health-check changes actually observed.

## 4. Evidence
Reference relevant Docker log messages, health-check responses,
and execution results.
Do not fabricate evidence.

## 5. Root Cause Analysis
Explain the confirmed root cause.
Clearly distinguish confirmed findings from hypotheses.

## 6. Affected Components
Identify the affected services and explain their impact.

## 7. Recommendations
Provide specific, actionable improvements based on the evidence.

## 8. Severity
Choose LOW, MEDIUM, HIGH, or CRITICAL.
Explain the reason for the selected severity.

## 9. Confidence Level
Choose HIGH, MEDIUM, or LOW.
Explain how strongly the available evidence supports the diagnosis.

Be precise, technical, concise, and evidence-driven.
Avoid generic recommendations and unsupported assumptions.
"""


class RCAReport(BaseModel):
    """Structured fields extracted alongside the markdown."""
    experiment_id: str
    target_service: str
    fault_type: str
    observed_status: str
    markdown: str = Field(description="Full RCA markdown report")


# ── Docker log collection ────────────────────────────────────

def collect_docker_logs(
    services: list[str] | None = None,
    tail: int = 100,
    compose_project_dir: str | None = None,
) -> dict[str, str]:
    """Run `docker compose logs --tail N` for each service. Returns {service: log_text}."""
    services = services or COMPOSE_SERVICES
    logs: dict[str, str] = {}

    for svc in services:
        cmd = ["docker", "compose", "logs", "--tail", str(tail), "--no-color", svc]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=15,
                cwd=compose_project_dir,
            )
            logs[svc] = result.stdout or result.stderr or "(no output)"
        except subprocess.TimeoutExpired:
            logs[svc] = "(log collection timed out)"
        except FileNotFoundError:
            logs[svc] = "(docker compose not found on PATH)"
        except Exception as exc:
            logs[svc] = f"(error collecting logs: {exc})"

    return logs


# ── LLM RCA generation ───────────────────────────────────────

def generate_rca(
    experiment: ChaosExperiment,
    result: dict[str, Any],
    logs: dict[str, str],
    model: ChatOpenAI | None = None,
) -> str:
    """Send experiment context + result + logs to LLM, return markdown RCA."""
    if model is None:
        model = ChatOpenAI(model="gpt-4o-mini", temperature=0.3)

    # Build experiment description
    params_summary = []
    if experiment.latency_ms is not None:
        params_summary.append(f"latency_ms={experiment.latency_ms}")
    if experiment.jitter_ms is not None:
        params_summary.append(f"jitter_ms={experiment.jitter_ms}")
    if experiment.rate_kb is not None:
        params_summary.append(f"rate_kb={experiment.rate_kb}")
    if experiment.timeout_ms is not None:
        params_summary.append(f"timeout_ms={experiment.timeout_ms}")
    if experiment.average_size is not None:
        params_summary.append(f"average_size={experiment.average_size}")
    params_str = ", ".join(params_summary) if params_summary else "none (full partition)"

    exp_description = (
        f"Experiment: {experiment.experiment_id}\n"
        f"Target: {experiment.target_service}\n"
        f"Fault type: {experiment.fault_type.value}\n"
        f"Parameters: {params_str}\n"
        f"Duration: {experiment.duration_seconds}s\n"
        f"Rationale: {experiment.rationale}"
    )

    result_description = (
        f"Observed status: {result.get('status', 'unknown')}\n"
        f"Health response: {json.dumps(result.get('health_response', {}), indent=2)}\n"
        f"Inject OK: {result.get('inject_ok', 'N/A')}\n"
        f"Cleanup OK: {result.get('cleanup_ok', 'N/A')}\n"
        f"Error: {result.get('error', 'none')}\n"
        f"Duration: {result.get('actual_duration_seconds', 0)}s"
    )

    logs_text = "\n\n".join(
        f"=== {svc} ===\n{text}" for svc, text in logs.items()
    )
    # Truncate logs to avoid token overflow (keep last ~12k chars)
    if len(logs_text) > 12000:
        logs_text = logs_text[-12000:]

    user_msg = (
        f"## Эксперимент\n{exp_description}\n\n"
        f"## Результат\n{result_description}\n\n"
        f"## Логи сервисов (последние строки)\n```\n{logs_text}\n```\n\n"
        f"Напиши RCA-отчёт."
    )

    response = model.invoke([
        SystemMessage(content=RCA_SYSTEM_PROMPT),
        HumanMessage(content=user_msg),
    ])

    return response.content


# ── Report persistence ────────────────────────────────────────

def save_rca_report(
    experiment_id: str,
    markdown: str,
    reports_dir: Path | None = None,
) -> Path:
    """Save RCA markdown to reports/chaos_report_{exp_id}.md."""
    out_dir = reports_dir or REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    filename = f"chaos_report_{experiment_id}.md"
    path = out_dir / filename

    header = (
        f"# Chaos Report: {experiment_id}\n"
        f"_Generated: {datetime.now(timezone.utc).isoformat()}_\n\n"
    )
    path.write_text(header + markdown, encoding="utf-8")
    logger.info("RCA report saved: %s", path)
    return path


# ── High-level analyze function (used by executor node) ──────

def analyze_experiment(
    experiment: ChaosExperiment,
    result: dict[str, Any],
    model: ChatOpenAI | None = None,
    compose_project_dir: str | None = None,
    reports_dir: Path | None = None,
) -> dict[str, Any]:
    """
    Full analysis pipeline for one experiment:
    1. Collect docker logs
    2. Generate RCA via LLM
    3. Save markdown report
    Returns dict with rca_markdown and report_path.
    """
    logger.info("Analyzing experiment %s ...", experiment.experiment_id)

    # 1. Collect logs
    logs = collect_docker_logs(compose_project_dir=compose_project_dir)
    logger.info("Collected logs from %d services", len(logs))

    # 2. LLM RCA
    rca_markdown = generate_rca(experiment, result, logs, model=model)
    logger.info("LLM generated RCA (%d chars)", len(rca_markdown))

    # 3. Save report
    report_path = save_rca_report(
        experiment.experiment_id, rca_markdown, reports_dir=reports_dir,
    )

    return {
        "experiment_id": experiment.experiment_id,
        "rca_markdown": rca_markdown,
        "report_path": str(report_path),
    }
