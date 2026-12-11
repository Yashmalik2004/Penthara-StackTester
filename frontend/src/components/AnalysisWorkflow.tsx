import { AlertTriangle, CheckCircle2, Circle, Database, Loader2, Play, RotateCcw, Sparkles, XCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/feedback";
import {
  ANALYSIS_STEPS, analysisPhase, analysisStatusInfo, currentStepMessage, elapsedLabel, stepStates,
  type AnalysisPhase,
} from "@/lib/analysisState";
import { fmtTime, humanize } from "@/lib/format";
import type { ExperimentDetail, Job } from "@/lib/types";
import { cn } from "@/lib/utils";

/**
 * The Resilience Analysis Agent's explicit workflow for one executed experiment:
 * Ready → (user clicks Start Analysis) → Running → Completed | Failed (→ Retry).
 * The agent never starts on its own; this panel is the only trigger in the UI.
 */
export function AnalysisWorkflow({
  detail, job, starting, onStart,
}: {
  detail: ExperimentDetail;
  job?: Job | null;
  starting: boolean;
  onStart: () => void;
}) {
  const phase = analysisPhase({ status: detail.analysis_status, canAnalyze: detail.can_analyze, job });
  const s = detail.summary;
  const status = analysisStatusInfo(phase === "ready" || phase === "unavailable" ? "not_started" : phase);
  const executed = detail.run.status === "completed" || detail.run.status === "interrupted" || detail.run.status === "failed"
    ? detail.run.status : null;

  return (
    <section aria-label="Resilience Analysis Agent" className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="font-mono text-sm text-ink">{s.experiment_id}</div>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] text-ink-3">
            <span>Target <span className="text-ink-2">{s.target_service}</span></span>
            <span>Fault <span className="text-ink-2">{humanize(s.fault_type)}</span></span>
            <span>
              Execution{" "}
              <span className="text-ink-2">
                {s.source === "legacy" ? "imported" : executed ? humanize(executed) : humanize(detail.run.status)}
                {s.finished_at ? ` · ${fmtTime(s.finished_at)}` : ""}
              </span>
            </span>
          </div>
        </div>
        <Badge tone={status.tone} data-testid="analysis-status">
          {phase === "running" ? <Loader2 className="size-3 animate-spin" /> : null} {status.label}
        </Badge>
      </div>

      <EvidenceLine detail={detail} />

      {phase === "ready" ? <ReadyState starting={starting} onStart={onStart} /> : null}
      {phase === "unavailable" ? (
        <Callout tone="neutral" title="Analysis unavailable">{detail.analyze_unavailable_reason ?? "This experiment cannot be analysed."}</Callout>
      ) : null}
      {phase === "running" ? <RunningState job={job ?? detail.analysis_job ?? null} /> : null}
      {phase === "completed" ? <CompletedState detail={detail} /> : null}
      {phase === "failed" ? (
        <FailedState
          error={job?.error ?? detail.rca?.error ?? detail.rca?.rca_markdown ?? "The analysis did not produce a report."}
          job={job}
          canRetry={detail.can_analyze}
          reason={detail.analyze_unavailable_reason}
          starting={starting}
          onRetry={onStart}
        />
      ) : null}
    </section>
  );
}

function EvidenceLine({ detail }: { detail: ExperimentDetail }) {
  const ev = detail.evidence;
  if (detail.summary.source === "legacy") return null;
  if (ev?.saved) {
    const services = Object.entries(ev.services ?? {});
    const lines = services.reduce((n, [, v]) => n + (v.lines || 0), 0);
    return (
      <div className="flex flex-wrap items-center gap-2 rounded-md border border-line bg-panel-2 px-3 py-2 text-[13px] text-ink-2">
        <Database className="size-3.5 text-good" />
        <span className="text-ink">Evidence ready for analysis</span>
        <span className="text-ink-3">
          · metrics, health checks and {lines.toLocaleString("en-US")} log line(s) from {services.length} service(s)
          {ev.collected_at ? `, saved ${fmtTime(ev.collected_at)}` : ""}
        </span>
      </div>
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-md border border-line bg-panel-2 px-3 py-2 text-[13px] text-ink-2">
      <Database className="size-3.5 text-warn" />
      <span className="text-ink">Metrics and health checks saved</span>
      <span className="text-ink-3">
        · service logs were not saved with this older run; they will be read from Docker when the analysis starts.
      </span>
    </div>
  );
}

function ReadyState({ starting, onStart }: { starting: boolean; onStart: () => void }) {
  return (
    <div className="flex flex-col gap-3 rounded-lg border border-accent/40 bg-accent-soft/40 p-4 sm:flex-row sm:items-center">
      <div className="flex-1 text-[13px] text-ink-2">
        <div className="mb-0.5 flex items-center gap-1.5 font-medium text-ink"><Sparkles className="size-4 text-accent" /> Ready for analysis</div>
        {/* The Resilience Analysis Agent runs only when you start it. It reads the saved evidence; it does not
        re-run the experiment, inject a fault or change any container. */}
      </div>
      <Button variant="primary" onClick={onStart} loading={starting} disabled={starting} className="h-10 px-5">
        {starting ? null : <Play className="size-4" />} Start Analysis
      </Button>
    </div>
  );
}

function RunningState({ job }: { job: Job | null }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, []);
  const stage = job?.stage ?? "initializing";
  const states = stepStates(stage, job?.status);
  const elapsed = elapsedLabel(job?.started_at, now);

  return (
    <div className="rounded-lg border border-accent/40 bg-panel-2 p-4" aria-live="polite">
      <div className="flex items-center gap-3">
        <WorkingIndicator />
        <div className="min-w-0 flex-1">
          <div className="text-sm font-medium text-ink" data-testid="analysis-message">{currentStepMessage(stage)}</div>
          <div className="text-xs text-ink-3">
            Resilience Analysis Agent is working{elapsed ? ` · ${elapsed} elapsed` : ""}. You can leave this page; the analysis continues.
          </div>
        </div>
        <Button variant="primary" disabled className="h-10 px-5">
          <Loader2 className="size-4 animate-spin" /> Analysis running
        </Button>
      </div>
      <StepList states={states} />
    </div>
  );
}

function CompletedState({ detail }: { detail: ExperimentDetail }) {
  return (
    <Callout tone="accent" icon={<CheckCircle2 className="size-4 text-good" />} title="Analysis completed">
      The RCA report below was generated {detail.rca?.generated_at ? fmtTime(detail.rca.generated_at) : ""} from this
      experiment's saved evidence. Its validation status and model metadata are shown with the report.
    </Callout>
  );
}

function FailedState({
  error, job, canRetry, reason, starting, onRetry,
}: {
  error: string; job?: Job | null; canRetry: boolean; reason: string | null; starting: boolean; onRetry: () => void;
}) {
  return (
    <div className="space-y-3">
      <Callout tone="critical" icon={<XCircle className="size-4 text-critical" />} title="Analysis failed">
        <div className="whitespace-pre-wrap break-words">{error}</div>
      </Callout>
      {job ? <StepList states={stepStates(job.stage, "failed")} /> : null}
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="primary" onClick={onRetry} loading={starting} disabled={!canRetry || starting}
          title={canRetry ? undefined : reason ?? undefined}>
          {starting ? null : <RotateCcw className="size-4" />} Retry Analysis
        </Button>
        <span className="text-xs text-ink-3">
          Retrying reuses the saved evidence. The experiment is not run again.
        </span>
      </div>
    </div>
  );
}

function StepList({ states }: { states: ReturnType<typeof stepStates> }) {
  return (
    <ol className="mt-4 grid gap-1.5 sm:grid-cols-2 lg:grid-cols-4" aria-label="Analysis steps">
      {ANALYSIS_STEPS.map((step, i) => {
        const st = states[i];
        return (
          <li
            key={step.stage}
            data-state={st}
            className={cn(
              "flex items-center gap-2 rounded border px-2.5 py-1.5 text-xs",
              st === "active" ? "border-accent/50 bg-accent-soft text-ink"
                : st === "failed" ? "border-critical/40 text-ink"
                : st === "done" ? "border-line text-ink-2" : "border-line text-ink-3",
            )}
          >
            {st === "done" ? <CheckCircle2 className="size-3.5 shrink-0 text-good" />
              : st === "active" ? <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" />
              : st === "failed" ? <AlertTriangle className="size-3.5 shrink-0 text-critical" />
              : <Circle className="size-3.5 shrink-0" />}
            <span className="truncate">{step.label.replace(/\.\.\.$/, "")}</span>
          </li>
        );
      })}
    </ol>
  );
}

/** Animated "agent is working" mark: an orbiting ring around a pulsing core. */
function WorkingIndicator() {
  return (
    <div className="relative grid size-10 shrink-0 place-items-center" role="img" aria-label="Analysis in progress">
      <span className="absolute inset-0 rounded-full border-2 border-accent/20" />
      <span className="absolute inset-0 animate-spin rounded-full border-2 border-transparent border-t-accent" />
      <span className="size-3 animate-pulse rounded-full bg-accent" />
    </div>
  );
}

export type { AnalysisPhase };
