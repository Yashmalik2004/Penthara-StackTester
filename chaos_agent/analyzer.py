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
You are a senior SRE performing Root Cause Analysis on a chaos engineering experiment.
You will receive:
- The experiment description (what fault was injected, on which service, with what parameters).
- The observed result (healthy / degraded / failed, plus the health-check response).
- The last 100 lines of docker logs from every service in the ensemble.

Write a concise RCA report in **Russian** using this exact markdown structure:

## Краткое описание
One-paragraph summary of what happened.

## Что сломалось
Bullet list of concrete failures observed in logs and health-check.

## Корневая причина
Technical explanation of WHY the failure occurred (connection pool exhaustion, timeout propagation, etc.).

## Затронутые компоненты
Which services were affected and how.

## Рекомендации
Actionable steps to make the system more resilient (retry policies, circuit breakers, connection pool tuning, graceful degradation, etc.).

## Уровень критичности
One of: LOW / MEDIUM / HIGH / CRITICAL — with a one-line justification.

Be specific. Reference actual log lines and error messages when possible. No fluff."""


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
