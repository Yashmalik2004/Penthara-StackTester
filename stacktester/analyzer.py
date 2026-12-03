"""AnalyzerAgent — collects docker logs after each experiment, sends to LLM for RCA, saves markdown report."""
from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from stacktester.metrics import ExperimentMetrics
from stacktester.models import ChaosExperiment
from stacktester.resilience import ResilienceAssessment

logger = logging.getLogger("stacktester.analyzer")

COMPOSE_SERVICES = ["api", "redis", "postgres", "toxiproxy-redis", "toxiproxy-db"]

REPORTS_DIR = Path("reports")


RCA_SYSTEM_PROMPT = """\
You are an experienced Site Reliability Engineer (SRE) performing Root Cause
Analysis (RCA) on a chaos engineering experiment.

You will receive three evidence sources:
1. Injected fault configuration (target service, fault type, parameters, duration).
2. Application-level performance metrics measured by active probes in three
   stages: BASELINE (before the fault), DURING_FAULT (while the fault was
   active) and RECOVERY (after the fault was removed). Metrics are given as
   JSON, together with a summary of probe errors actually observed.
3. Health-check results and recent Docker logs from the API, Redis, PostgreSQL
   and Toxiproxy services.

METRIC DEFINITIONS (computed by the metrics module — the source of truth):
- average_latency_ms / p95_latency_ms / max_latency_ms: CLIENT-SIDE end-to-end
  response time of every probe request (PUT and GET), successful or failed.
  P95 uses the nearest-rank method; with fewer than 20 samples it equals the max.
- average_app_latency_ms: latency reported BY THE APPLICATION in its response
  body (server-side processing time). It is a different measurement from
  client-side latency; never mix or substitute one for the other.
- success_rate / error_rate: percentage of individual requests that
  succeeded / failed. total_requests counts every PUT and GET separately.
- latency_samples: number of valid client-side latency values used.
- malformed_entries: probe records that could not be interpreted.
- latency_increase_percent: (during_fault avg - baseline avg) / baseline avg x 100.
- latency_reduction_percent: (during_fault avg - recovery avg) / during_fault avg x 100.
- recovery_status:
    recovered       - a recovery probe cycle had a successful PUT and GET and
                      an average latency <= 1.5x baseline average;
    not_recovered   - recovery probes ran but none met those criteria;
    undetermined    - not enough data to decide (e.g. cleanup failed, no baseline);
    not_applicable  - the fault was never injected.
- recovery_time_seconds: seconds from successful fault cleanup until the first
  qualifying recovery cycle completed; null when not measured.
- null means "not measured / not calculable". Report it as N/A.

MANDATORY EVIDENCE RULES:
1. Never fabricate latency numbers, percentages, errors, log lines or recovery times.
2. Treat the provided metrics as the source of truth for performance. Quote them;
   do not recalculate them differently.
3. Do not confuse client-side response time with application-reported latency.
4. Do not claim connection pool exhaustion without explicit supporting evidence.
   Not every closed connection indicates pool exhaustion.
5. Do not claim circuit breaker activation unless the health-check circuit
   breaker state or log/probe error messages confirm it.
6. An HTTP 200 / "healthy" health check does not by itself mean the application
   performed normally; check it against the probe metrics.
7. Do not attribute an issue to the fault merely because both happened in the
   same experiment; state the supporting evidence (timing, error messages, stage
   comparison).
8. If evidence is insufficient, state explicitly that the root cause cannot be
   conclusively determined.
9. If logs, health checks and metrics disagree, call out the discrepancy.
10. Never describe recovery_status "not_recovered", "undetermined" or
    "not_applicable" as a successful recovery.
11. If the fault was not injected (inject_ok = false), say so plainly and do not
    analyse it as if the fault had been active.
12. Do not recommend increasing timeouts by default; evaluate the evidence first.
    Do not claim any recommendation has been implemented or tested.
13. Label statements as "Observed:" (direct fact from data), "Supported:"
    (conclusion backed by cited evidence) or "Hypothesis:" (needs further
    investigation) in the Root Cause Analysis section.
14. The RESILIENCE ASSESSMENT is computed deterministically in Python. Explain
    it; never recalculate the overall or dimension scores, never change the
    classification, and never call the experiment resilient when the
    classification says otherwise. A "healthy" health check does not make an
    experiment resilient.
15. Do not claim the application failed or became unavailable when the
    during-fault error rate is 0%; describe slow-but-successful requests as a
    performance degradation, not an outage.
16. Recommendations and severity must be consistent with the weakest assessed
    dimensions (e.g. a low performance score warrants latency-related
    recommendations even when availability is intact).

Write in professional technical English. Use EXACTLY this Markdown structure:

## 1. Executive Summary
Short explanation of the experiment and its outcome.

## 2. Experiment Configuration
Target service, fault type, injected fault parameters, configured duration.

## 3. Performance Comparison
Reproduce the provided performance comparison table VERBATIM (it is generated
from the metrics; do not edit values). Missing values are shown as N/A.

## 4. Performance Impact
How latency changed during the fault (quote latency_increase_percent), whether
requests failed (quote error rates and observed probe errors), how behaviour
compared with baseline, and whether performance returned close to normal
(quote latency_reduction_percent).

## 5. Recovery Analysis
State recovery_status and recovery_time_seconds exactly as given, and which
recovery-stage metrics support the conclusion.

## 6. Evidence from Logs and Health Checks
Summarise relevant log lines and health-check results, quoting actual messages.
If logs contain nothing relevant, say so.

## 7. Root Cause Analysis
Most likely explanation, separating Observed / Supported / Hypothesis.

## 8. Affected Components
Components directly affected by the fault and downstream components showing
symptoms, each with its supporting evidence.

## 9. Recommendations
Practical engineering recommendations relevant to the observed behaviour only.

## 10. Severity and Confidence
Severity: LOW / MEDIUM / HIGH / CRITICAL — with a brief justification.
Confidence: LOW / MEDIUM / HIGH — with a brief justification.

## 11. Resilience Assessment
Do NOT write a score table here: the score summary table is inserted
automatically above your text. Explain, using the provided assessment JSON:
the overall score and classification (quote them exactly); for each dimension
(availability, performance, recovery, fault containment) what its score means
and which evidence produced it, or why it is unavailable; any overrides
applied; and every warning. Note that the health-check status is reported
separately from the resilience classification.

Be precise, concise and evidence-driven. Avoid generic advice.
"""

REQUIRED_SECTIONS = [
    "1. Executive Summary",
    "2. Experiment Configuration",
    "3. Performance Comparison",
    "4. Performance Impact",
    "5. Recovery Analysis",
    "6. Evidence from Logs and Health Checks",
    "7. Root Cause Analysis",
    "8. Affected Components",
    "9. Recommendations",
    "10. Severity and Confidence",
    "11. Resilience Assessment",
]

STAGE_LABELS = [("baseline", "Baseline"), ("during_fault", "During Fault"), ("recovery", "Recovery")]
MAX_ERROR_GROUPS_PER_STAGE = 5


# ── Metrics → analyzer input (deterministic) ─────────────────

def _plain(value: Any) -> Any:
    """Enum → its value; everything else unchanged."""
    return value.value if isinstance(value, Enum) else value


def extract_metrics(result: dict[str, Any]) -> dict[str, Any] | None:
    """Return the experiment metrics as a JSON-safe dict, or None if unavailable.

    Values are passed through ExperimentMetrics validation so the analyzer sees
    exactly what the metrics module produced (no re-derivation).
    """
    raw = result.get("metrics")
    if raw is None:
        return None
    try:
        return ExperimentMetrics.model_validate(raw).model_dump(mode="json")
    except Exception as exc:
        logger.warning("Experiment metrics are malformed, omitting them: %s", exc)
        return None


def summarize_probe_errors(result: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Group failed probe requests per stage by (method, error_type, status, error)."""
    summary: dict[str, list[dict[str, Any]]] = {}
    observations = result.get("observations")
    if not isinstance(observations, dict):
        return summary
    for stage, _ in STAGE_LABELS:
        groups: dict[tuple, int] = {}
        cycles = observations.get(stage)
        for cycle in cycles if isinstance(cycles, list) else []:
            if not isinstance(cycle, dict):
                continue
            if cycle.get("error") and not cycle.get("observations"):
                key = ("-", "probe_exception", None, str(cycle["error"])[:300])
                groups[key] = groups.get(key, 0) + 1
            for req in cycle.get("observations") or []:
                if isinstance(req, dict) and req.get("success") is False:
                    key = (req.get("method"), req.get("error_type"),
                           req.get("status_code"), req.get("error"))
                    groups[key] = groups.get(key, 0) + 1
        if groups:
            ranked = sorted(groups.items(), key=lambda kv: -kv[1])[:MAX_ERROR_GROUPS_PER_STAGE]
            summary[stage] = [
                {"method": m, "error_type": t, "status_code": c, "error": e, "count": n}
                for (m, t, c, e), n in ranked
            ]
    return summary


def _fmt(value: Any, unit: str = "") -> str:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return "N/A"
    if isinstance(value, int):
        return str(value)
    return f"{value:.2f}{unit}"


def format_performance_table(metrics: dict[str, Any] | None) -> str:
    """Render the Performance Comparison table + comparison lines from metrics."""
    metrics = metrics or {}
    rows = [
        ("Average latency (client)", "average_latency_ms", " ms"),
        ("P95 latency (client)", "p95_latency_ms", " ms"),
        ("Maximum latency (client)", "max_latency_ms", " ms"),
        ("Average application latency", "average_app_latency_ms", " ms"),
        ("Success rate", "success_rate", "%"),
        ("Error rate", "error_rate", "%"),
        ("Total requests", "total_requests", ""),
        ("Failed requests", "failed_requests", ""),
    ]
    lines = [
        "| Metric | Baseline | During Fault | Recovery |",
        "|---|---:|---:|---:|",
    ]
    for label, field, unit in rows:
        cells = []
        for stage, _ in STAGE_LABELS:
            stage_data = metrics.get(stage) if isinstance(metrics.get(stage), dict) else {}
            cells.append(_fmt(stage_data.get(field), unit) if stage_data else "N/A")
        lines.append(f"| {label} | " + " | ".join(cells) + " |")

    recovery_time = metrics.get("recovery_time_seconds")
    lines += [
        "",
        f"- Latency increase during fault: {_fmt(metrics.get('latency_increase_percent'), '%')}",
        f"- Latency reduction after recovery: {_fmt(metrics.get('latency_reduction_percent'), '%')}",
        f"- Recovery status: {metrics.get('recovery_status') or 'N/A'}",
        f"- Recovery time: {_fmt(recovery_time, ' s') if recovery_time is not None else 'N/A'}",
    ]
    if not metrics:
        lines.append("- Metrics were not available for this experiment.")
    return "\n".join(lines)


_SECTION3_RE = re.compile(r"^##\s*3\.\s*Performance Comparison[^\n]*\n", re.MULTILINE)
_NEXT_SECTION_RE = re.compile(r"^##\s", re.MULTILINE)


def enforce_performance_table(markdown: str, table: str) -> str:
    """Replace the body of section 3 with the deterministic table (insert if missing)."""
    section = f"## 3. Performance Comparison\n\n{table}\n\n"
    m = _SECTION3_RE.search(markdown)
    if m:
        nxt = _NEXT_SECTION_RE.search(markdown, m.end())
        end = nxt.start() if nxt else len(markdown)
        return markdown[:m.start()] + section + markdown[end:]
    nxt = re.search(r"^##\s*4\.", markdown, re.MULTILINE)
    if nxt:
        return markdown[:nxt.start()] + section + markdown[nxt.start():]
    return markdown.rstrip() + "\n\n" + section


def extract_resilience(result: dict[str, Any]) -> dict[str, Any] | None:
    """Return the Python-computed resilience assessment as JSON-safe data (or None)."""
    raw = result.get("resilience_assessment")
    if raw is None:
        return None
    try:
        return ResilienceAssessment.model_validate(raw).model_dump(mode="json")
    except Exception as exc:
        logger.warning("Resilience assessment is malformed, omitting it: %s", exc)
        return None


RESILIENCE_DIMENSIONS = [
    ("availability", "Availability"),
    ("performance", "Performance"),
    ("recovery", "Recovery"),
    ("containment", "Fault containment"),
]


def format_resilience_section(assessment: dict[str, Any] | None) -> str:
    """Render the deterministic resilience score summary (no LLM involvement)."""
    if not assessment:
        return "_Resilience assessment was not available for this experiment._"
    dims = assessment.get("dimension_evidence") or {}
    weights = assessment.get("weights") or {}
    lines = ["| Dimension | Score | Weight | Status |", "|---|---:|---:|---|"]
    for key, label in RESILIENCE_DIMENSIONS:
        d = dims.get(key) or {}
        if d.get("available"):
            status = "assessed"
        else:
            status = f"unavailable: {d.get('reason_unavailable') or 'n/a'}"
        weight = weights.get(key)
        weight_str = f"{weight * 100:.0f}%" if isinstance(weight, (int, float)) else "N/A"
        lines.append(f"| {label} | {_fmt(assessment.get(f'{key}_score'))} | {weight_str} | {status} |")
    lines.append(f"| **Overall** | **{_fmt(assessment.get('overall_score'))}** | | |")
    lines += [
        "",
        f"- Classification: **{assessment.get('classification') or 'N/A'}**",
        f"- Health-check status (reported separately): {assessment.get('health_check_status') or 'N/A'}",
    ]
    lines += [f"- Override: {item}" for item in assessment.get("overrides_applied") or []]
    lines += [f"- Warning: {item}" for item in assessment.get("warnings") or []]
    return "\n".join(lines)


_SECTION11_RE = re.compile(r"^##\s*11\.\s*Resilience Assessment[^\n]*\n", re.MULTILINE)


def enforce_resilience_section(markdown: str, summary: str) -> str:
    """Put the deterministic score summary at the top of section 11 (append section if missing)."""
    m = _SECTION11_RE.search(markdown)
    if m:
        rest = markdown[m.end():].lstrip("\n")
        return markdown[:m.end()] + "\n" + summary + "\n\n" + rest
    return (markdown.rstrip() + "\n\n## 11. Resilience Assessment\n\n" + summary
            + "\n\n_No narrative explanation was generated for this section._\n")


def missing_sections(markdown: str) -> list[str]:
    """Required section headings that are absent from the report."""
    return [
        title for title in REQUIRED_SECTIONS
        if not re.search(rf"^##\s*{re.escape(title)}", markdown, re.MULTILINE | re.IGNORECASE)
    ]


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
    if experiment.size_variation is not None:
        params_summary.append(f"size_variation={experiment.size_variation}")
    if experiment.delay_us is not None:
        params_summary.append(f"delay_us={experiment.delay_us}")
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
        f"Observed status: {_plain(result.get('status', 'unknown'))}\n"
        f"Health response: {json.dumps(result.get('health_response', {}), indent=2)}\n"
        f"Inject OK: {result.get('inject_ok', 'N/A')}\n"
        f"Cleanup OK: {result.get('cleanup_ok', 'N/A')}\n"
        f"Cleanup completed at: {result.get('cleanup_completed_at') or 'N/A'}\n"
        f"Error: {result.get('error', 'none')}\n"
        f"Duration: {result.get('actual_duration_seconds', 0)}s"
    )

    metrics = extract_metrics(result)
    metrics_json = json.dumps(metrics, indent=2) if metrics is not None else "null"
    errors_json = json.dumps(summarize_probe_errors(result), indent=2)
    table = format_performance_table(metrics)
    resilience = extract_resilience(result)
    resilience_json = json.dumps(resilience, indent=2) if resilience is not None else "null"
    resilience_summary = format_resilience_section(resilience)

    logs_text = "\n\n".join(
        f"=== {svc} ===\n{text}" for svc, text in logs.items()
    )
    # Truncate logs to avoid token overflow (keep last ~12k chars)
    if len(logs_text) > 12000:
        logs_text = logs_text[-12000:]

    user_msg = (
        f"## Experiment Configuration\n{exp_description}\n\n"
        f"## Execution Result and Health Check\n{result_description}\n\n"
        "## Experiment Metrics (JSON, source of truth; null = not measured)\n"
        f"```json\n{metrics_json}\n```\n\n"
        "## Observed Probe Errors (failed requests grouped per stage, with counts)\n"
        f"```json\n{errors_json}\n```\n\n"
        "## Performance Comparison Table (reproduce verbatim in section 3)\n"
        f"{table}\n\n"
        "## Resilience Assessment (computed deterministically in Python; explain it, "
        "do not recalculate scores or change the classification)\n"
        f"```json\n{resilience_json}\n```\n\n"
        f"## Service Logs (most recent lines)\n```\n{logs_text}\n```\n\n"
        "Write the RCA report using the required structure."
    )

    response = model.invoke([
        SystemMessage(content=RCA_SYSTEM_PROMPT),
        HumanMessage(content=user_msg),
    ])
    content = response.content if isinstance(response.content, str) else str(response.content)

    # Guarantee the numbers in the report are the measured ones, not LLM transcriptions.
    markdown = enforce_performance_table(content, table)
    markdown = enforce_resilience_section(markdown, resilience_summary)
    missing = missing_sections(markdown)
    if missing:
        logger.warning("RCA for %s is missing sections: %s", experiment.experiment_id, missing)
    return markdown


# ── Report persistence ────────────────────────────────────────

def save_rca_report(
    experiment_id: str,
    markdown: str,
    reports_dir: Path | None = None,
) -> Path:
    """Save RCA markdown to reports/stacktester_report_{exp_id}.md."""
    out_dir = reports_dir or REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    filename = f"stacktester_report_{experiment_id}.md"
    path = out_dir / filename

    header = (
        f"# StackTester Report: {experiment_id}\n"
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
        "missing_sections": missing_sections(rca_markdown),
    }
