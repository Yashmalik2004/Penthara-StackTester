import { AlertTriangle, CheckCircle2, CircleHelp, Cpu, Info, XCircle } from "lucide-react";
import type { ReactNode } from "react";
import { Badge } from "@/components/ui/badge";
import { Callout } from "@/components/ui/feedback";
import {
  LEGACY_REPORT_TEXT, formatDuration, formatUsage, isLegacyReport, providerModel, sourceLabel, validationInfo,
} from "@/lib/analyzerInfo";
import { fmtTime } from "@/lib/format";
import type { RcaInfo, ValidationIssue } from "@/lib/types";

const ICONS = { good: CheckCircle2, warn: AlertTriangle, critical: XCircle, neutral: CircleHelp } as const;

export function ValidationBadge({ status }: { status: string | null | undefined }) {
  const info = validationInfo(status);
  const Icon = ICONS[info.tone];
  return (
    <Badge tone={info.tone} title={info.description}>
      <Icon className="size-3" /> {info.label}
    </Badge>
  );
}

/** Compact provenance + validation panel shown above an RCA report. */
export function AnalyzerInfo({ rca }: { rca: RcaInfo }) {
  if (isLegacyReport(rca)) {
    return (
      <div className="mb-4 flex flex-wrap items-center gap-2 rounded-md border border-line bg-panel-2 px-3 py-2 text-[13px] text-ink-3">
        <Info className="size-3.5 shrink-0" />
        <span>{LEGACY_REPORT_TEXT}</span>
        {rca.generated_at ? <span className="text-ink-3">· Generated {fmtTime(rca.generated_at)}</span> : null}
      </div>
    );
  }
  const meta = rca.analyzer!;
  const usage = formatUsage(meta.usage);
  const validation = rca.validation;
  const evidence = rca.evidence_summary;
  const window = evidence?.log_window;

  return (
    <div className="mb-4 space-y-3">
      <section aria-label="Analyzer information" className="rounded-md border border-line bg-panel-2 px-3 py-2.5">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-[13px] font-medium text-ink">
            <Cpu className="size-3.5 text-ink-3" /> Analyzer information
          </div>
          <ValidationBadge status={rca.validation_status ?? meta.validation_status} />
        </div>
        <dl className="grid gap-x-6 gap-y-1.5 text-[12px] sm:grid-cols-2 xl:grid-cols-3">
          <Row k="Provider / model"><span className="font-mono">{providerModel(meta)}</span></Row>
          <Row k="Temperature">{meta.temperature ?? "—"}</Row>
          <Row k="Prompt version">v{meta.prompt_version}</Row>
          <Row k="Generated">{fmtTime(meta.generated_at ?? rca.generated_at, true)}</Row>
          <Row k="Analysis duration">
            {formatDuration(meta.duration_seconds)}
            {meta.llm_duration_seconds != null ? <span className="text-ink-3"> (LLM {formatDuration(meta.llm_duration_seconds)})</span> : null}
          </Row>
          <Row k="Token usage">{usage ?? <span className="text-ink-3">Not reported by provider</span>}</Row>
          <Row k="Source">{sourceLabel(meta.source)}</Row>
          {meta.response_id ? <Row k="Response ID"><span className="break-all font-mono">{meta.response_id}</span></Row> : null}
          <Row k="Log window (UTC)">
            {window?.applied
              ? <span className="font-mono">{shortTime(window.since)} → {shortTime(window.until)}</span>
              : <span className="text-warn">Not restricted to the experiment</span>}
          </Row>
        </dl>
      </section>

      {validation?.status === "failed" ? (
        <Callout tone="critical" icon={<XCircle className="size-4 text-critical" />} title="RCA validation failed">
          The LLM narrative below contradicts the measured results. The performance table (section 3) and the
          score table (section 11) are generated from the measurements and remain correct.
        </Callout>
      ) : null}

      {validation && (validation.errors.length || validation.warnings.length) ? (
        <details className="rounded-md border border-line bg-panel-2 px-3 py-2 text-[13px]" open={validation.status === "failed"}>
          <summary className="cursor-pointer text-ink-2">
            Validation findings: {validation.errors.length} error(s), {validation.warnings.length} warning(s)
          </summary>
          <ul className="mt-2 space-y-1.5">
            {[...validation.errors, ...validation.warnings].map((issue, i) => <IssueRow key={i} issue={issue} />)}
          </ul>
        </details>
      ) : null}

      {evidence?.limitations?.length ? (
        <details className="rounded-md border border-line bg-panel-2 px-3 py-2 text-[13px]">
          <summary className="cursor-pointer text-ink-2">Evidence limitations ({evidence.limitations.length})</summary>
          <ul className="mt-2 list-disc space-y-1 pl-5 text-ink-3">
            {evidence.limitations.map((l, i) => <li key={i}>{l}</li>)}
          </ul>
        </details>
      ) : null}

      {rca.raw_llm_output ? (
        <details className="rounded-md border border-line bg-panel-2 px-3 py-2 text-[13px]">
          <summary className="cursor-pointer text-ink-2">Original LLM output (unmodified, for debugging)</summary>
          <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-ink-3">{rca.raw_llm_output}</pre>
        </details>
      ) : null}
    </div>
  );
}

function IssueRow({ issue }: { issue: ValidationIssue }) {
  return (
    <li className="flex gap-2">
      <Badge tone={issue.severity === "error" ? "critical" : "warn"} className="h-fit">{issue.severity}</Badge>
      <div className="min-w-0">
        <div className="text-ink-2">{issue.message}</div>
        {issue.excerpt ? <div className="mt-0.5 truncate font-mono text-[11px] text-ink-3" title={issue.excerpt}>“{issue.excerpt}”</div> : null}
      </div>
    </li>
  );
}

function Row({ k, children }: { k: string; children: ReactNode }) {
  return (
    <div className="flex min-w-0 justify-between gap-3 sm:block">
      <dt className="text-ink-3">{k}</dt>
      <dd className="min-w-0 text-ink">{children}</dd>
    </div>
  );
}

function shortTime(iso: string | null): string {
  return iso ? iso.replace("T", " ").replace(/\.\d+Z$/, "Z") : "—";
}
