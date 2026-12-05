"""Resilience Analysis Agent — evidence-grounded RCA for one experiment.

Pipeline (``analyze_experiment``):
1. Evidence (deterministic, ``stacktester.evidence``): experiment timeline, service
   logs restricted to the experiment window and prioritised per service, health
   checks, circuit-breaker evidence, grouped probe errors, metrics and the
   Python-computed resilience assessment.
2. One LLM call (model from ``stacktester.llm_config.create_analyzer_model``)
   writes the qualitative RCA.
3. Deterministic sections (performance table, resilience score table) are
   enforced; the narrative is validated against the evidence
   (``stacktester.rca_validation``) without being rewritten.
4. The report and its provenance metadata are persisted.

The analysis runs only when explicitly requested (dashboard "Start Analysis" or
``run_executor.py --analyze``); the executor never calls it. Logs are normally the
ones the executor saved right after the experiment (``saved_logs``).
"""
from __future__ import annotations

import json
import logging
import math
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage

from stacktester import evidence as evidence_mod
from stacktester import llm_config, rca_validation
from stacktester.metrics import ExperimentMetrics
from stacktester.models import ResilienceTest
from stacktester.resilience import ResilienceAssessment

logger = logging.getLogger("stacktester.analyzer")

COMPOSE_SERVICES = evidence_mod.COMPOSE_SERVICES

REPORTS_DIR = Path("reports")

# Bump whenever RCA_SYSTEM_PROMPT or the evidence layout sent to the LLM changes.
PROMPT_VERSION = "2.2"


RCA_SYSTEM_PROMPT = """\
You are an experienced Site Reliability Engineer (SRE) performing Root Cause
Analysis (RCA) on a resilience test.

You will receive a structured evidence package for ONE experiment:
1. Injected fault configuration (target service, fault type, parameters, duration).
2. The experiment timeline (UTC). Each event states its basis: "recorded" (a
   timestamp the executor stored), "derived" (computed from recorded values) or
   "unavailable".
3. Application-level performance metrics measured by active probes in three
   stages: BASELINE (before the fault), DURING_FAULT (while the fault was
   active) and RECOVERY (after the fault was removed). Metrics are given as
   JSON, together with a summary of probe errors actually observed.
4. Health checks (pre-flight and post-fault) and circuit-breaker evidence
   (breaker states from health checks, transitions found in the API log, and
   fast-fail probe errors).
5. Service logs from the API, Redis, PostgreSQL and both Toxiproxy instances,
   restricted to the experiment's time window and selected by priority (errors,
   exceptions, breaker transitions, connection failures, Toxiproxy events,
   recovery). Each entry is "<UTC timestamp> [<category>] <text>"; "(xN, last T)"
   means the same line repeated N times. Logs that were not selected are counted
   as omitted, not shown.
6. The deterministic resilience assessment.
7. A list of evidence limitations (missing timestamps, services without logs...).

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
    not_recovered   - recovery probes ran but none met those criteria (when a
                      recovery window was used: requests were still failing
                      when the window ended);
    recovery_timeout - the recovery observation window ended while requests
                      were succeeding again but latency was still above 1.5x
                      baseline: neither a confirmed recovery nor a failure;
    undetermined    - not enough data to decide (e.g. cleanup failed, no baseline);
    not_applicable  - the fault was never injected.
- recovery_time_seconds: seconds from successful fault cleanup until the first
  qualifying recovery cycle completed; null when not measured.
- recovery_window_seconds / recovery_observation_ended: how long recovery was
  observed and whether it ended because recovery was confirmed ("healthy") or
  because the window elapsed ("window_elapsed"). Absent in older results.
- truncated_requests: requests cut short so the fault could be removed on
  schedule; they are excluded from the stage's rates and latency.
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
10. Never describe recovery_status "not_recovered", "recovery_timeout",
    "undetermined" or "not_applicable" as a successful recovery.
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
17. Every number you write must appear in the evidence (or be a unit conversion
    of one). Never invent log entries, timestamps, metric values or counts.
18. Never claim a service failed, was unavailable or lost connections unless its
    health check, probe errors, breaker state or its own log entries show it.
    A service whose health checks stayed "ok" and that produced no errors must be
    described as unaffected.
19. When making a root-cause claim, cite its evidence inline, naming the service
    and source, e.g. "(api log 05:50:47Z: pg INSERT failed after retries)" or
    "(metrics: during_fault error_rate 100.0%)".
20. Distinguish observed facts from hypotheses everywhere, not only in section 7.
21. Use the evidence limitations: say which evidence is missing and how it
    limits confidence. If log timestamps were not restricted to the experiment
    window, say that the logs may include unrelated events.

RESILIENCE CLASSIFICATION RULES (apply to every section):
A. The classification is assigned ONLY by the deterministic Python resilience
   engine and is given to you under "Authoritative Resilience Classification".
   Never assign, infer, upgrade, downgrade or rename it yourself.
B. Use that exact label (e.g. RESILIENT, PARTIALLY_RESILIENT, NON_RESILIENT,
   INCONCLUSIVE, NOT_APPLICABLE) whenever you state the experiment's
   classification, and state the same label in the Executive Summary and in the
   Resilience Assessment. Never use a different label, or "resilient" as a
   verdict, anywhere else in the report (summary, root cause, recommendations).
C. A healthy final health check (HTTP 200 / status "healthy") is NOT evidence that
   the experiment is RESILIENT. Never write that the experiment, system or
   application is resilient because the health check passed.
D. Service recovery is a separate dimension from the overall classification. A
   service can recover fully (recovery_status "recovered") while the experiment is
   PARTIALLY_RESILIENT or NON_RESILIENT, e.g. because performance or availability
   degraded during the fault. Describe recovery as recovery, never as resilience.
E. Never contradict the supplied overall score, the dimension scores or the
   classification. When it helps, explain which dimension scores kept the
   experiment from a higher classification.
F. You may mention another classification only to explain it (e.g. "would have
   required a higher performance score to be RESILIENT", "is not RESILIENT");
   phrase such references so they cannot be read as the experiment's result.

Write in professional technical English. Use EXACTLY this Markdown structure:

## 1. Executive Summary
Short explanation of the experiment and its outcome. State the deterministic
classification and overall score exactly as supplied, and keep health-check
status and recovery separate from that classification.

## 2. Experiment Configuration
Experiment ID, target service, fault type, injected fault parameters,
configured duration (one "Label: value" line each).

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
Summarise relevant log lines (with their timestamps and service), health-check
results and circuit-breaker evidence, quoting actual messages, in timeline
order. If logs contain nothing relevant, say so. End with "Evidence
limitations:" listing missing or incomplete evidence (or "none").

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
the overall score and classification (quote them exactly, identical to the
Executive Summary); for each dimension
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
    window = metrics.get("recovery_window_seconds")
    if window is not None:  # methodology 1.1 results only; older reports are unchanged
        lines.append(
            f"- Recovery observation: {metrics.get('recovery_cycles_observed') or 0} cycle(s) "
            f"within a {_fmt(window, ' s')} window, ended: "
            f"{metrics.get('recovery_observation_ended') or 'N/A'}")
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


# ── Docker log collection ────────────────────────────────────

def collect_docker_logs(
    services: list[str] | None = None,
    tail: int = 100,
    compose_project_dir: str | None = None,
) -> dict[str, str]:
    """Legacy: last N lines per service, NOT restricted to an experiment window.

    The analysis pipeline uses ``evidence.collect_window_logs`` instead; this is
    kept for callers that only need a quick look at recent output.
    """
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


# ── LLM input ────────────────────────────────────────────────

def _experiment_description(experiment: ResilienceTest) -> str:
    params = evidence_mod.fault_configuration(experiment)["parameters"]
    params_str = (", ".join(f"{k}={v}" for k, v in params.items())
                  if isinstance(params, dict) else params)
    return (
        f"Experiment: {experiment.experiment_id}\n"
        f"Target: {experiment.target_service}\n"
        f"Fault type: {experiment.fault_type.value}\n"
        f"Parameters: {params_str}\n"
        f"Duration: {experiment.duration_seconds}s\n"
        f"Rationale: {experiment.rationale}"
    )


def _result_description(result: dict[str, Any]) -> str:
    text = (
        f"Observed status: {_plain(result.get('status', 'unknown'))}\n"
        f"Health response: {json.dumps(result.get('health_response', {}), indent=2, default=str)}\n"
        f"Inject OK: {result.get('inject_ok', 'N/A')}\n"
        f"Cleanup OK: {result.get('cleanup_ok', 'N/A')}\n"
        f"Cleanup completed at: {result.get('cleanup_completed_at') or 'N/A'}\n"
        f"Error: {result.get('error', 'none')}\n"
        f"Duration: {result.get('actual_duration_seconds', 0)}s"
    )
    if result.get("cleanup_method"):
        text += (f"\nCleanup method: {result.get('cleanup_method')} "
                 f"(verified: {result.get('cleanup_verified')})")
    if isinstance(result.get("baseline_health"), dict):
        bh = result["baseline_health"]
        text += (f"\nPre-flight health before baseline: status={bh.get('status')}, "
                 f"ready={bh.get('ready')}, open circuit breakers={bh.get('open_circuit_breakers') or []}")
    if result.get("preflight_warning"):
        text += f"\nPre-flight warning: {result.get('preflight_warning')}"
    return text


def _logs_block(service_logs: dict[str, Any]) -> str:
    window = service_logs.get("window") or {}
    if window.get("applied"):
        head = (f"Window (UTC): {window.get('since')} → {window.get('until')} "
                f"(experiment start/end ± {window.get('padding_seconds')} s, basis: {window.get('basis')})")
    else:
        head = "Window: NOT APPLIED — experiment timestamps unavailable; logs may include unrelated events"
    parts = [head]
    for svc, info in (service_logs.get("services") or {}).items():
        status = info.get("status")
        summary = (f"status={status}, lines in window={info.get('lines_in_window')}, "
                   f"selected entries={info.get('entries_selected')}, "
                   f"lines omitted={info.get('lines_omitted')}")
        if info.get("error"):
            summary += f", error={info['error']}"
        body = "\n".join(info.get("entries") or []) or "(no log lines)"
        parts.append(f"=== {svc} === ({summary})\n{body}")
    return "\n\n".join(parts)


def authoritative_classification_block(assessment: dict[str, Any] | None) -> str:
    """The deterministic verdict, stated first so the narrative cannot drift from it."""
    if not assessment:
        return ("## Authoritative Resilience Classification\n"
                "No deterministic resilience assessment is available for this experiment. "
                "Do not assign a classification; say that it was not assessed.")
    dims = ", ".join(f"{label.lower()} {_fmt(assessment.get(f'{key}_score'))}"
                     for key, label in RESILIENCE_DIMENSIONS)
    return (
        "## Authoritative Resilience Classification (deterministic Python engine; source of truth)\n"
        f"- Classification: {assessment.get('classification') or 'N/A'}\n"
        f"- Overall score: {_fmt(assessment.get('overall_score'))}/100\n"
        f"- Dimension scores: {dims}\n"
        f"- Health-check status (reported separately, does not decide the classification): "
        f"{assessment.get('health_check_status') or 'N/A'}\n"
        "Use exactly this classification throughout the report. A healthy health check or a "
        "successful recovery does not change it."
    )


def build_user_message(experiment: ResilienceTest, result: dict[str, Any],
                       evidence: dict[str, Any], table: str) -> str:
    """Render the structured evidence object as the LLM's input (every part of it)."""
    metrics = extract_metrics(result)
    health = {"health_checks": evidence["health_checks"],
              "circuit_breaker_transitions": evidence["circuit_breaker_transitions"]}
    limitations = evidence.get("evidence_limitations") or []

    def js(value: Any) -> str:
        return json.dumps(value, indent=2, default=str)

    return (
        f"{authoritative_classification_block(evidence.get('resilience_assessment'))}\n\n"
        f"## Experiment Configuration\n{_experiment_description(experiment)}\n\n"
        f"## Execution Result and Health Check\n{_result_description(result)}\n\n"
        "## Experiment Timeline (UTC; basis = recorded | derived | unavailable)\n"
        f"```json\n{js(evidence['timeline'])}\n```\n\n"
        "## Experiment Metrics (JSON, source of truth; null = not measured)\n"
        f"```json\n{js(metrics) if metrics is not None else 'null'}\n```\n\n"
        "## Observed Probe Errors (failed requests grouped per stage, with counts)\n"
        f"```json\n{js(evidence['probe_errors'])}\n```\n\n"
        "## Health Checks and Circuit-Breaker Evidence\n"
        f"```json\n{js(health)}\n```\n\n"
        "## Performance Comparison Table (reproduce verbatim in section 3)\n"
        f"{table}\n\n"
        "## Resilience Assessment (computed deterministically in Python; explain it, "
        "do not recalculate scores or change the classification)\n"
        f"```json\n{js(evidence['resilience_assessment']) if evidence['resilience_assessment'] is not None else 'null'}\n```\n\n"
        "## Service Logs (experiment window, prioritised per service)\n"
        f"```\n{_logs_block(evidence['service_logs'])}\n```\n\n"
        "## Evidence Limitations\n"
        + ("\n".join(f"- {item}" for item in limitations) if limitations else "- none")
        + "\n\nWrite the RCA report using the required structure."
    )


# ── LLM RCA generation ───────────────────────────────────────

@dataclass
class RCAGeneration:
    """Everything one Analyzer generation produced."""
    markdown: str                         # final report (deterministic sections enforced)
    raw_markdown: str                     # the LLM's reply, unmodified
    evidence: dict[str, Any]
    validation: dict[str, Any]
    llm: dict[str, Any] = field(default_factory=dict)   # response metadata
    llm_seconds: float = 0.0
    missing: list[str] = field(default_factory=list)


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def response_metadata(response: Any) -> dict[str, Any]:
    """Provider metadata from a LangChain AIMessage; absent values stay None (never invented)."""
    meta = getattr(response, "response_metadata", None)
    meta = meta if isinstance(meta, dict) else {}
    usage = None
    um = getattr(response, "usage_metadata", None)
    if isinstance(um, dict) and any(_int_or_none(um.get(k)) is not None
                                    for k in ("input_tokens", "output_tokens", "total_tokens")):
        usage = {k: _int_or_none(um.get(k)) for k in ("input_tokens", "output_tokens", "total_tokens")}
    elif isinstance(meta.get("token_usage"), dict):
        tu = meta["token_usage"]
        usage = {"input_tokens": _int_or_none(tu.get("prompt_tokens")),
                 "output_tokens": _int_or_none(tu.get("completion_tokens")),
                 "total_tokens": _int_or_none(tu.get("total_tokens"))}
        if all(v is None for v in usage.values()):
            usage = None
    response_id = meta.get("id") if isinstance(meta.get("id"), str) else None
    if response_id is None:
        mid = getattr(response, "id", None)   # LangChain run ids ("run-…", "lc_…") are not provider ids
        if isinstance(mid, str) and not mid.startswith(("run-", "lc_")):
            response_id = mid
    model_name = meta.get("model_name") or meta.get("model")
    finish = meta.get("finish_reason")
    return {
        "response_model": model_name if isinstance(model_name, str) else None,
        "response_id": response_id,
        "finish_reason": finish if isinstance(finish, str) else None,
        "usage": usage,
    }


def _as_log_evidence(logs: Any) -> evidence_mod.LogEvidence | None:
    if logs is None:
        return None
    if isinstance(logs, evidence_mod.LogEvidence):
        return logs
    return evidence_mod.log_evidence_from_text({k: str(v) for k, v in dict(logs).items()})


def revalidate_report(experiment: ResilienceTest, result: dict[str, Any],
                      report: dict[str, Any], saved_logs: dict[str, Any]) -> dict[str, Any]:
    """Run the current deterministic validator on an existing, stored RCA report.

    Rebuilds the same evidence object the report was generated from (stored result
    + the experiment's saved logs) and validates the stored text. Never calls the
    LLM, never reads Docker, never modifies the report, result or evidence.
    The LLM's unmodified reply is validated when it was stored (reports whose
    validation did not pass); otherwise the stored final report is used.
    """
    markdown = report.get("rca_markdown") or ""
    llm_text = report.get("raw_llm_output") or markdown
    metrics = extract_metrics(result)
    evidence = evidence_mod.build_evidence(
        experiment, result, metrics=metrics, resilience=extract_resilience(result),
        probe_errors=summarize_probe_errors(result),
        logs=evidence_mod.log_evidence_from_dict(saved_logs))
    validation = rca_validation.validate_rca(llm_text, markdown, evidence, REQUIRED_SECTIONS)
    validation["validated_text"] = "raw_llm_output" if report.get("raw_llm_output") else "final_report"
    return validation


# Progress stages reported (in this order) while an analysis runs. Each is reported
# when that step actually starts; nothing is reported ahead of the work.
ANALYSIS_STAGES = (
    "loading_evidence", "evaluating_metrics", "examining_logs",
    "generating_rca", "validating", "saving",
)

ProgressCallback = Callable[[str], None]


def _report(progress: ProgressCallback | None, stage: str) -> None:
    if progress is not None:
        try:
            progress(stage)
        except Exception:  # noqa: BLE001 — progress display must never break analysis
            logger.debug("progress callback failed for stage %s", stage, exc_info=True)


def generate_rca_detailed(
    experiment: ResilienceTest,
    result: dict[str, Any],
    logs: Any,
    model: Any | None = None,
    progress: ProgressCallback | None = None,
) -> RCAGeneration:
    """Build the evidence, call the LLM once, enforce deterministic sections, validate."""
    if model is None:
        model = llm_config.create_analyzer_model()

    _report(progress, "evaluating_metrics")
    metrics = extract_metrics(result)
    table = format_performance_table(metrics)
    resilience = extract_resilience(result)
    _report(progress, "examining_logs")
    evidence = evidence_mod.build_evidence(
        experiment, result, metrics=metrics, resilience=resilience,
        probe_errors=summarize_probe_errors(result), logs=_as_log_evidence(logs))
    user_msg = build_user_message(experiment, result, evidence, table)

    _report(progress, "generating_rca")
    t0 = time.perf_counter()
    response = model.invoke([
        SystemMessage(content=RCA_SYSTEM_PROMPT),
        HumanMessage(content=user_msg),
    ])
    llm_seconds = time.perf_counter() - t0
    content = response.content if isinstance(response.content, str) else str(response.content)

    _report(progress, "validating")
    # Guarantee the numbers in the report are the measured ones, not LLM transcriptions.
    markdown = enforce_performance_table(content, table)
    markdown = enforce_resilience_section(markdown, format_resilience_section(resilience))
    missing = missing_sections(markdown)
    if missing:
        logger.warning("RCA for %s is missing sections: %s", experiment.experiment_id, missing)
    validation = rca_validation.validate_rca(content, markdown, evidence, REQUIRED_SECTIONS)
    if validation["status"] != rca_validation.PASSED:
        logger.warning("RCA validation for %s: %s (%d error(s), %d warning(s))",
                       experiment.experiment_id, validation["status"],
                       len(validation["errors"]), len(validation["warnings"]))
    return RCAGeneration(markdown=markdown, raw_markdown=content, evidence=evidence,
                         validation=validation, llm=response_metadata(response),
                         llm_seconds=llm_seconds, missing=missing)


def generate_rca(
    experiment: ResilienceTest,
    result: dict[str, Any],
    logs: Any,
    model: Any | None = None,
) -> str:
    """Markdown RCA only (see :func:`generate_rca_detailed` for evidence/metadata/validation)."""
    return generate_rca_detailed(experiment, result, logs, model=model).markdown


# ── Report persistence ────────────────────────────────────────

def _unique_report_path(out_dir: Path, experiment_id: str) -> Path:
    """Never overwrite an existing report: experiment IDs repeat across plans and runs."""
    path = out_dir / f"stacktester_report_{experiment_id}.md"
    if not path.exists():
        return path
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    for n in range(100):
        suffix = f"_{stamp}" + (f"-{n}" if n else "")
        candidate = out_dir / f"stacktester_report_{experiment_id}{suffix}.md"
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"could not find a free report filename for {experiment_id}")


def save_rca_report(
    experiment_id: str,
    markdown: str,
    reports_dir: Path | None = None,
    provenance: dict[str, Any] | None = None,
) -> Path:
    """Save RCA markdown to reports/stacktester_report_{exp_id}[ _timestamp].md (never overwrites)."""
    out_dir = reports_dir or REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    path = _unique_report_path(out_dir, experiment_id)

    header = (
        f"# StackTester Report: {experiment_id}\n"
        f"_Generated: {(provenance or {}).get('generated_at') or datetime.now(timezone.utc).isoformat()}_\n"
    )
    if provenance:
        header += (
            f"_Analyzer: {provenance.get('provider')}/{provenance.get('model')} · "
            f"temperature {provenance.get('temperature')} · prompt v{provenance.get('prompt_version')} · "
            f"validation: {provenance.get('validation_status')}_\n"
        )
    path.write_text(header + "\n" + markdown, encoding="utf-8")
    logger.info("RCA report saved: %s", path)
    return path


# ── High-level analyze function (used by executor node and dashboard job) ──

class AnalysisFailed(RuntimeError):
    """Analysis could not produce a report; ``record`` holds the failure details."""

    def __init__(self, message: str, record: dict[str, Any]) -> None:
        super().__init__(message)
        self.record = record


def _temperature(value: float) -> float | None:
    return None if isinstance(value, float) and math.isnan(value) else value


def _metadata(config: llm_config.AnalyzerLLMConfig | None, *, source: str, status: str,
              started: datetime, t0: float, validation_status: str | None,
              llm: dict[str, Any] | None = None, llm_seconds: float | None = None,
              generated_at: str | None = None,
              prompt_version: str | None = None) -> dict[str, Any]:
    llm = llm or {}
    if config is not None:
        provider, model, temperature = config.provider, config.model, _temperature(config.temperature)
    else:  # configuration itself was invalid: report what was requested
        view = llm_config.settings_view()
        provider, model, temperature = view["provider"], view["model"], view["temperature"]
    return {
        "provider": provider,
        "model": model,
        "response_model": llm.get("response_model"),
        "temperature": temperature,
        "prompt_version": prompt_version or PROMPT_VERSION,
        "evidence_schema_version": evidence_mod.EVIDENCE_SCHEMA_VERSION,
        "validator_version": rca_validation.VALIDATOR_VERSION,
        "started_at": started.isoformat(),
        "generated_at": generated_at,
        "duration_seconds": round(time.perf_counter() - t0, 3),
        "llm_duration_seconds": round(llm_seconds, 3) if llm_seconds is not None else None,
        "usage": llm.get("usage"),
        "response_id": llm.get("response_id"),
        "finish_reason": llm.get("finish_reason"),
        "source": source,
        "status": status,
        "validation_status": validation_status,
    }


def analyze_experiment(
    experiment: ResilienceTest,
    result: dict[str, Any],
    model: Any | None = None,
    compose_project_dir: str | None = None,
    reports_dir: Path | None = None,
    *,
    source: str = "executor",
    config: llm_config.AnalyzerLLMConfig | None = None,
    log_runner: Any | None = None,
    saved_logs: Any | None = None,
    progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """
    Full analysis pipeline for one experiment:
    1. Load the service logs saved by the executor (``saved_logs``), or collect
       them for the experiment's own time window when none were saved
    2. Build the structured evidence and generate the RCA with the configured LLM
    3. Validate the narrative against the evidence
    4. Save the markdown report (never overwriting an existing file)

    Returns the analysis record (markdown, report path, provenance metadata,
    validation and an evidence summary). Raises :class:`AnalysisFailed` (with a
    failure record) when no report could be produced.
    """
    started = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    logger.info("Analyzing experiment %s ...", experiment.experiment_id)

    try:
        if model is None:
            config = config or llm_config.load_analyzer_config()
            model = llm_config.create_analyzer_model(config)
        else:
            config = config or llm_config.config_from_model(model)
    except Exception as exc:
        raise _failure(experiment, exc, config, source, started, t0) from exc
    logger.info("Analyzer model: %s/%s (temperature %s, prompt v%s)",
                config.provider, config.model, config.temperature, PROMPT_VERSION)

    # 1. Experiment-window logs
    _report(progress, "loading_evidence")
    if saved_logs is not None:
        logs = (saved_logs if isinstance(saved_logs, evidence_mod.LogEvidence)
                else evidence_mod.log_evidence_from_dict(saved_logs))
        window = logs.window
        logger.info("Loaded saved logs from %d services (collected %s)", len(logs.services),
                    logs.collected_at or "n/a")
    else:
        window = evidence_mod.experiment_window(result)
        logs = evidence_mod.collect_window_logs(window, compose_project_dir=compose_project_dir,
                                                runner=log_runner)
        logger.info("Collected logs from %d services (window %s → %s)", len(logs.services),
                    evidence_mod.iso(window.since) or "n/a", evidence_mod.iso(window.until) or "n/a")

    # 2–3. LLM RCA + validation
    try:
        gen = generate_rca_detailed(experiment, result, logs, model=model, progress=progress)
    except Exception as exc:
        raise _failure(experiment, exc, config, source, started, t0) from exc
    generated_at = datetime.now(timezone.utc).isoformat()
    logger.info("LLM generated RCA (%d chars) in %.1fs; validation: %s",
                len(gen.markdown), gen.llm_seconds, gen.validation["status"])

    metadata = _metadata(config, source=source, status="completed", started=started, t0=t0,
                         validation_status=gen.validation["status"], llm=gen.llm,
                         llm_seconds=gen.llm_seconds, generated_at=generated_at)

    # 4. Save report
    _report(progress, "saving")
    report_path = save_rca_report(experiment.experiment_id, gen.markdown,
                                  reports_dir=reports_dir, provenance=metadata)
    metadata["duration_seconds"] = round(time.perf_counter() - t0, 3)

    record: dict[str, Any] = {
        "experiment_id": experiment.experiment_id,
        "status": "completed",
        "rca_markdown": gen.markdown,
        "report_path": str(report_path),
        "missing_sections": gen.missing,
        "generated_at": generated_at,
        "analyzer": metadata,
        "validation_status": gen.validation["status"],
        "validation": gen.validation,
        "evidence_summary": evidence_mod.evidence_summary(gen.evidence),
    }
    if gen.validation["status"] != rca_validation.PASSED:
        record["raw_llm_output"] = gen.raw_markdown   # unmodified reply, for debugging
    return record


def _failure(experiment: ResilienceTest, exc: BaseException,
             config: llm_config.AnalyzerLLMConfig | None, source: str,
             started: datetime, t0: float) -> AnalysisFailed:
    message = llm_config.describe_error(exc, config)
    logger.error("Analysis failed for %s: %s", experiment.experiment_id, message)
    record = {
        "experiment_id": experiment.experiment_id,
        "status": "failed",
        "rca_markdown": f"Analysis failed: {message}",
        "report_path": "",
        "missing_sections": [],
        "error": message,
        "analyzer": _metadata(config, source=source, status="failed", started=started, t0=t0,
                              validation_status=None),
    }
    return AnalysisFailed(message, record)
