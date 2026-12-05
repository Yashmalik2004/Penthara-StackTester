"""Consolidated (multi-experiment) analysis — a second task of the Resilience Analysis Agent.

This is not a separate agent. It uses the same model factory
(``stacktester.llm_config``), the same metadata and report conventions, and a
rule-based validator from ``stacktester.rca_validation``. Only the task and the
prompt differ: instead of one experiment's raw evidence, the model receives the
*already validated individual RCA reports* plus compact, deterministic summaries
of each experiment (configuration, metrics per stage, resilience assessment,
evidence limitations). Raw service logs are never combined into this prompt.

Deterministic content (experiments table, per-experiment availability and
performance table, score distribution, report references) is generated in
Python and enforced in the report, exactly like the individual report's
performance and score tables. No combined numerical score is calculated.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from stacktester import analyzer
from stacktester import llm_config
from stacktester import rca_validation

logger = logging.getLogger("stacktester.consolidated_analysis")

CONSOLIDATED_PROMPT_VERSION = "1.0"
MAX_SECTION_CHARS = 1800          # per individual-report section passed to the model
MAX_INDIVIDUAL_REPORTS = 5

CONSOLIDATED_SECTIONS = [
    "1. Executive Summary",
    "2. Experiments Covered",
    "3. Overall Resilience Assessment",
    "4. Experiment Comparison",
    "5. Availability and Performance Comparison",
    "6. Common Failure Patterns",
    "7. Infrastructure Weaknesses",
    "8. Root Cause Comparison",
    "9. Recovery Behaviour Analysis",
    "10. Fault Containment Analysis",
    "11. Cross-Experiment Findings",
    "12. Prioritised Recommendations",
    "13. Individual Experiment Report References",
    "14. Evidence Limitations",
]

# Sections of each individual RCA passed to the model (headings from analyzer.REQUIRED_SECTIONS).
INDIVIDUAL_SECTIONS = [
    "1. Executive Summary",
    "5. Recovery Analysis",
    "7. Root Cause Analysis",
    "8. Affected Components",
    "9. Recommendations",
    "10. Severity and Confidence",
]

CONSOLIDATION_STAGES = ("generating_consolidated", "validating_consolidated", "saving_consolidated")

CONSOLIDATED_SYSTEM_PROMPT = """\
You are an experienced Site Reliability Engineer writing ONE consolidated resilience
analysis across several independent resilience tests of the same Docker Compose stack.

You receive, for every experiment: its configuration, deterministic metrics per stage
(baseline, during fault, recovery), its deterministic resilience assessment (score and
classification computed by Python, never by you), its evidence limitations, and excerpts
of its individual, already validated RCA report.

Rules:
1. Use only the data provided. Do not invent numbers, services, errors or events.
2. The individual scores and classifications are authoritative. Never recalculate,
   average or combine them into a new score, and never state an "overall score". The
   overall assessment is qualitative and must explain how it was reached (e.g. by the
   distribution of the individual classifications).
3. Use the exact classification labels (RESILIENT, PARTIALLY_RESILIENT, NON_RESILIENT,
   NOT_APPLICABLE) when naming an experiment's classification.
4. The experiments ran independently, at different times. Do not claim correlations,
   causal links or interactions between experiments unless the provided evidence shows them.
5. Do not claim a common root cause unless at least two individual reports support the
   same cause with their own evidence; otherwise describe it as a hypothesis.
6. Label statements so the reader can tell them apart:
   **[Observed]** directly measured facts from the metrics/assessments,
   **[Individual report: <experiment_id>]** findings taken from an individual RCA,
   **[Cross-experiment]** your comparison or interpretation across experiments,
   **[Hypothesis]** possibilities that need further verification.
7. Always refer to experiments by their experiment_id.
8. Recommendations must be prioritised (P1 highest) and each must name the experiment(s)
   and finding(s) that motivate it.
9. Report missing or weak evidence honestly in section 14.

Write Markdown with exactly these 14 sections, each starting with "## N. Title":
""" + "\n".join(f"## {s}" for s in CONSOLIDATED_SECTIONS) + """

Sections 2, 5 (its table) and 13 are filled in by Python with deterministic tables; for
those, write at most two sentences of commentary. Keep the whole report concise.
"""

ProgressCallback = Callable[[str], None]


# ── Inputs ───────────────────────────────────────────────────

def section_text(markdown: str, title: str) -> str | None:
    """Body of '## <title>' up to the next '## ' heading (None when absent)."""
    m = re.search(rf"^##\s*{re.escape(title)}[^\n]*\n", markdown or "", re.MULTILINE | re.IGNORECASE)
    if not m:
        return None
    nxt = re.search(r"^##\s", markdown[m.end():], re.MULTILINE)
    body = markdown[m.end(): m.end() + nxt.start()] if nxt else markdown[m.end():]
    return body.strip() or None


def _clip(text: str | None, limit: int = MAX_SECTION_CHARS) -> str | None:
    if text is None:
        return None
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


_FAULT_FIELDS = ("duration_seconds", "latency_ms", "jitter_ms", "timeout_ms", "rate_kb")
_STAGE_FIELDS = ("success_rate", "error_rate", "average_latency_ms", "p95_latency_ms",
                 "total_requests", "failed_requests")


@dataclass
class ExperimentInput:
    """One selected experiment: its saved result, configuration and completed individual RCA."""
    record_id: str
    report_id: str
    configuration: Mapping[str, Any]
    result: Mapping[str, Any]
    analysis: Mapping[str, Any]


def experiment_summary(item: ExperimentInput) -> dict[str, Any]:
    """Compact, deterministic summary of one experiment (no raw logs)."""
    result = dict(item.result)
    metrics = analyzer.extract_metrics(result) or {}
    assessment = analyzer.extract_resilience(result) or {}
    analysis = item.analysis or {}
    evidence = analysis.get("evidence_summary") or {}
    rca = analysis.get("rca_markdown") or ""
    return {
        "experiment_id": result.get("experiment_id"),
        "record_id": item.record_id,
        "report_id": item.report_id,
        "target_service": result.get("target_service"),
        "fault_type": result.get("fault_type"),
        "fault_configuration": {k: item.configuration.get(k) for k in _FAULT_FIELDS
                                if item.configuration.get(k) is not None},
        "executed_at": result.get("started_at"),
        "health_status": result.get("status"),
        "inject_ok": result.get("inject_ok"),
        "cleanup_ok": result.get("cleanup_ok"),
        "resilience_assessment": {
            "overall_score": assessment.get("overall_score"),
            "classification": assessment.get("classification"),
            **{f"{k}_score": assessment.get(f"{k}_score") for k, _ in analyzer.RESILIENCE_DIMENSIONS},
            "health_check_status": assessment.get("health_check_status"),
            "warnings": assessment.get("warnings") or [],
        },
        "metrics": {
            **{stage: {f: (metrics.get(stage) or {}).get(f) for f in _STAGE_FIELDS}
               for stage, _ in analyzer.STAGE_LABELS},
            "latency_increase_percent": metrics.get("latency_increase_percent"),
            "recovery_status": metrics.get("recovery_status"),
            "recovery_time_seconds": metrics.get("recovery_time_seconds"),
        },
        "individual_report": {
            "generated_at": analysis.get("generated_at"),
            "validation_status": analysis.get("validation_status"),
            "sections": {title: _clip(section_text(rca, title)) for title in INDIVIDUAL_SECTIONS},
        },
        "evidence_limitations": list(evidence.get("limitations") or []),
        "log_window": evidence.get("log_window"),
    }


def build_consolidated_message(summaries: list[dict[str, Any]]) -> str:
    blocks = [f"Experiments analysed: {len(summaries)} (independent runs; order as selected).", ""]
    for i, s in enumerate(summaries, 1):
        blocks += [f"### Experiment {i}: {s['experiment_id']}", "```json",
                   json.dumps(s, indent=2, ensure_ascii=False, default=str), "```", ""]
    blocks.append("Write the consolidated report now, following the rules and the 14 sections.")
    return "\n".join(blocks)


# ── Deterministic sections ───────────────────────────────────

def _v(value: Any, unit: str = "") -> str:
    return "N/A" if value is None else f"{value}{unit}"


def experiments_table(summaries: list[dict[str, Any]]) -> str:
    lines = ["| # | Experiment | Target | Fault | Configuration | Executed | Score | Classification | RCA validation |",
             "|---:|---|---|---|---|---|---:|---|---|"]
    for i, s in enumerate(summaries, 1):
        cfg = ", ".join(f"{k}={v}" for k, v in s["fault_configuration"].items()) or "—"
        ra = s["resilience_assessment"]
        lines.append(
            f"| {i} | `{s['experiment_id']}` | {s['target_service']} | {s['fault_type']} | {cfg} | "
            f"{s.get('executed_at') or 'N/A'} | {_v(ra.get('overall_score'))} | {ra.get('classification') or 'N/A'} | "
            f"{s['individual_report'].get('validation_status') or 'legacy (not validated)'} |")
    return "\n".join(lines)


def assessment_overview(summaries: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    scores = []
    for s in summaries:
        ra = s["resilience_assessment"]
        counts[ra.get("classification") or "UNASSESSED"] = counts.get(ra.get("classification") or "UNASSESSED", 0) + 1
        if isinstance(ra.get("overall_score"), (int, float)):
            scores.append(ra["overall_score"])
    lines = [
        "_Methodology: no combined score is calculated. Each experiment keeps its own deterministic "
        "resilience score and classification (stacktester/resilience.py); this overview only "
        "summarises their distribution._",
        "",
        "| Classification | Experiments |",
        "|---|---:|",
        *[f"| {k} | {v} |" for k, v in sorted(counts.items())],
        "",
        f"- Individual score range: {min(scores)}–{max(scores)} (of 100)" if scores
        else "- Individual score range: N/A",
    ]
    return "\n".join(lines)


def comparison_table(summaries: list[dict[str, Any]]) -> str:
    lines = ["| Experiment | Success rate (baseline → during → recovery) | Error rate during fault | "
             "P95 latency (baseline → during) | Recovery | Recovery time |",
             "|---|---|---:|---|---|---:|"]
    for s in summaries:
        m = s["metrics"]
        b, d, r = m.get("baseline") or {}, m.get("during_fault") or {}, m.get("recovery") or {}
        lines.append(
            f"| `{s['experiment_id']}` | {_v(b.get('success_rate'), '%')} → {_v(d.get('success_rate'), '%')} → "
            f"{_v(r.get('success_rate'), '%')} | {_v(d.get('error_rate'), '%')} | "
            f"{_v(b.get('p95_latency_ms'), ' ms')} → {_v(d.get('p95_latency_ms'), ' ms')} | "
            f"{m.get('recovery_status') or 'N/A'} | {_v(m.get('recovery_time_seconds'), ' s')} |")
    return "\n".join(lines)


def references_table(summaries: list[dict[str, Any]], report_paths: Mapping[str, str | None]) -> str:
    lines = ["| Experiment | Report ID | Report file | Generated | Validation |", "|---|---|---|---|---|"]
    for s in summaries:
        ir = s["individual_report"]
        path = report_paths.get(s["experiment_id"])
        lines.append(f"| `{s['experiment_id']}` | `{s['report_id']}` | {f'`{Path(path).name}`' if path else 'N/A'} | "
                     f"{ir.get('generated_at') or 'N/A'} | {ir.get('validation_status') or 'legacy (not validated)'} |")
    lines += ["", "_Each experiment keeps its own individual RCA report; this consolidated report "
                  "does not replace or modify them._"]
    return "\n".join(lines)


def _enforce(markdown: str, title: str, body: str, *, keep_narrative: bool) -> str:
    """Put deterministic ``body`` at the start of section ``title`` (insert the section if missing)."""
    number = int(title.split(".", 1)[0])
    m = re.search(rf"^##\s*{re.escape(title)}[^\n]*\n", markdown, re.MULTILINE | re.IGNORECASE)
    if m:
        nxt = re.search(r"^##\s", markdown[m.end():], re.MULTILINE)
        end = m.end() + nxt.start() if nxt else len(markdown)
        narrative = markdown[m.end():end].strip()
        content = body + ("\n\n" + narrative if keep_narrative and narrative else "")
        return markdown[:m.start()] + f"## {title}\n\n{content}\n\n" + markdown[end:]
    # Insert before the next higher-numbered section that exists.
    for later in CONSOLIDATED_SECTIONS[number:]:
        nm = re.search(rf"^##\s*{re.escape(later)}", markdown, re.MULTILINE | re.IGNORECASE)
        if nm:
            return markdown[:nm.start()] + f"## {title}\n\n{body}\n\n" + markdown[nm.start():]
    return markdown.rstrip() + f"\n\n## {title}\n\n{body}\n"


def enforce_deterministic_sections(markdown: str, summaries: list[dict[str, Any]],
                                   report_paths: Mapping[str, str | None]) -> str:
    md = _enforce(markdown, "2. Experiments Covered", experiments_table(summaries), keep_narrative=True)
    md = _enforce(md, "3. Overall Resilience Assessment", assessment_overview(summaries), keep_narrative=True)
    md = _enforce(md, "5. Availability and Performance Comparison", comparison_table(summaries), keep_narrative=True)
    md = _enforce(md, "13. Individual Experiment Report References",
                  references_table(summaries, report_paths), keep_narrative=False)
    return md


def missing_consolidated_sections(markdown: str) -> list[str]:
    return [t for t in CONSOLIDATED_SECTIONS
            if not re.search(rf"^##\s*{re.escape(t)}", markdown, re.MULTILINE | re.IGNORECASE)]


# ── Persistence ──────────────────────────────────────────────

def save_consolidated_report(batch_id: str, markdown: str, reports_dir: Path | None = None,
                             provenance: Mapping[str, Any] | None = None,
                             experiment_ids: list[str] | None = None) -> Path:
    """reports/stacktester_consolidated_<batch_id>[_timestamp].md — never overwrites any file."""
    out_dir = reports_dir or analyzer.REPORTS_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"stacktester_consolidated_{batch_id}.md"
    if path.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        path = out_dir / f"stacktester_consolidated_{batch_id}_{stamp}.md"
        n = 1
        while path.exists():
            path = out_dir / f"stacktester_consolidated_{batch_id}_{stamp}-{n}.md"
            n += 1
    prov = provenance or {}
    header = (f"# StackTester Consolidated Resilience Analysis: {batch_id}\n"
              f"_Generated: {prov.get('generated_at') or datetime.now(timezone.utc).isoformat()}_\n"
              f"_Experiments: {', '.join(experiment_ids or [])}_\n")
    if prov:
        header += (f"_Analyzer: {prov.get('provider')}/{prov.get('model')} · temperature "
                   f"{prov.get('temperature')} · consolidated prompt v{prov.get('prompt_version')} · "
                   f"validation: {prov.get('validation_status')}_\n")
    path.write_text(header + "\n" + markdown, encoding="utf-8")
    logger.info("Consolidated report saved: %s", path)
    return path


# ── Pipeline ─────────────────────────────────────────────────

def _report(progress: ProgressCallback | None, stage: str) -> None:
    if progress is not None:
        try:
            progress(stage)
        except Exception:  # noqa: BLE001
            logger.debug("progress callback failed", exc_info=True)


def consolidate(
    batch_id: str,
    items: list[ExperimentInput],
    *,
    model: Any | None = None,
    config: llm_config.AnalyzerLLMConfig | None = None,
    reports_dir: Path | None = None,
    source: str = "dashboard",
    progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Generate, validate and save one consolidated report. Raises analyzer.AnalysisFailed."""
    started = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    if not items:
        raise ValueError("consolidation needs at least one experiment")
    if len(items) > MAX_INDIVIDUAL_REPORTS:
        raise ValueError(f"at most {MAX_INDIVIDUAL_REPORTS} experiments can be consolidated")

    def failure(exc: BaseException) -> analyzer.AnalysisFailed:
        message = llm_config.describe_error(exc, config)
        logger.error("Consolidated analysis %s failed: %s", batch_id, message)
        meta = analyzer._metadata(config, source=source, status="failed", started=started, t0=t0,
                                  validation_status=None, prompt_version=CONSOLIDATED_PROMPT_VERSION)
        meta["task"] = "consolidated"
        return analyzer.AnalysisFailed(message, {
            "status": "failed", "rca_markdown": f"Consolidated analysis failed: {message}",
            "report_path": None, "error": message, "analyzer": meta,
            "experiment_ids": [dict(i.result).get("experiment_id") for i in items],
        })

    try:
        if model is None:
            config = config or llm_config.load_analyzer_config()
            model = llm_config.create_analyzer_model(config)
        else:
            config = config or llm_config.config_from_model(model)
    except Exception as exc:
        raise failure(exc) from exc

    summaries = [experiment_summary(i) for i in items]
    _report(progress, "generating_consolidated")
    t_llm = time.perf_counter()
    try:
        response = model.invoke([SystemMessage(content=CONSOLIDATED_SYSTEM_PROMPT),
                                 HumanMessage(content=build_consolidated_message(summaries))])
    except Exception as exc:
        raise failure(exc) from exc
    llm_seconds = time.perf_counter() - t_llm
    content = response.content if isinstance(response.content, str) else str(response.content)

    _report(progress, "validating_consolidated")
    paths = {s["experiment_id"]: (i.analysis or {}).get("report_path") for s, i in zip(summaries, items)}
    markdown = enforce_deterministic_sections(content, summaries, paths)
    validation = rca_validation.validate_consolidated(
        content, markdown,
        [{"experiment_id": s["experiment_id"], **s["resilience_assessment"]} for s in summaries],
        CONSOLIDATED_SECTIONS)
    generated_at = datetime.now(timezone.utc).isoformat()
    meta = analyzer._metadata(config, source=source, status="completed", started=started, t0=t0,
                              validation_status=validation["status"], llm=analyzer.response_metadata(response),
                              llm_seconds=llm_seconds, generated_at=generated_at,
                              prompt_version=CONSOLIDATED_PROMPT_VERSION)
    meta["task"] = "consolidated"

    _report(progress, "saving_consolidated")
    ids = [s["experiment_id"] for s in summaries]
    path = save_consolidated_report(batch_id, markdown, reports_dir=reports_dir, provenance=meta,
                                    experiment_ids=ids)
    meta["duration_seconds"] = round(time.perf_counter() - t0, 3)
    record: dict[str, Any] = {
        "status": "completed",
        "rca_markdown": markdown,
        "report_path": str(path),
        "generated_at": generated_at,
        "missing_sections": missing_consolidated_sections(markdown),
        "experiment_ids": ids,
        "individual_report_ids": [s["report_id"] for s in summaries],
        "analyzer": meta,
        "validation_status": validation["status"],
        "validation": validation,
    }
    if validation["status"] != rca_validation.PASSED:
        record["raw_llm_output"] = content
    return record
