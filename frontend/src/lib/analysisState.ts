/**
 * Presentation rules for the explicit ("Start Analysis") Resilience Analysis Agent
 * workflow. Pure and dependency-free so it can be tested with `node --test`.
 *
 * Step messages map one-to-one to stages the backend reports when that work
 * actually starts (stacktester/analyzer.py ANALYSIS_STAGES). Nothing here
 * estimates percentages or marks a step done before a later stage has begun.
 */
// Type-only import: erased at runtime, so `node --test` never loads types.ts.
import type { AnalysisStatus, Job } from "./types";

export type AnalysisPhase = "unavailable" | "ready" | "running" | "completed" | "failed";
export type StepState = "done" | "active" | "pending" | "failed";

export const ANALYSIS_STEPS: readonly { stage: string; label: string }[] = [
  { stage: "initializing", label: "Initializing analysis..." },
  { stage: "loading_evidence", label: "Loading experiment evidence..." },
  { stage: "evaluating_metrics", label: "Evaluating metrics and recovery behaviour..." },
  { stage: "examining_logs", label: "Examining logs and health checks..." },
  { stage: "generating_rca", label: "Generating root-cause analysis..." },
  { stage: "validating", label: "Validating the report..." },
  { stage: "saving", label: "Saving analysis results..." },
];

const ACTIVE_JOB = new Set(["queued", "running"]);

/** Which state the Analysis Agent panel is in. A live job wins over stored status. */
export function analysisPhase(input: {
  status?: AnalysisStatus | null;
  canAnalyze: boolean;
  job?: Pick<Job, "status"> | null;
}): AnalysisPhase {
  const { status, canAnalyze, job } = input;
  if (job && ACTIVE_JOB.has(job.status)) return "running";
  if (job?.status === "failed") return "failed";
  if (job?.status === "completed") return "completed";
  if (status === "running") return "running";
  if (status === "completed") return "completed";
  if (status === "failed") return "failed";
  return canAnalyze ? "ready" : "unavailable";
}

/** Index of the step for a backend stage; "queued" counts as initializing. */
export function stepIndex(stage: string | null | undefined): number {
  if (!stage || stage === "queued") return 0;
  if (stage === "completed") return ANALYSIS_STEPS.length;
  const i = ANALYSIS_STEPS.findIndex((s) => s.stage === stage);
  return i === -1 ? 0 : i;
}

/** Per-step state: steps before the current stage are done, the current one is active (or failed). */
export function stepStates(stage: string | null | undefined, jobStatus: Job["status"] | undefined): StepState[] {
  const current = stepIndex(stage);
  return ANALYSIS_STEPS.map((_, i) => {
    if (jobStatus === "completed" || i < current) return "done";
    if (i === current) return jobStatus === "failed" || jobStatus === "cancelled" ? "failed" : "active";
    return "pending";
  });
}

/** The message for what the backend is doing right now. */
export function currentStepMessage(stage: string | null | undefined): string {
  const i = stepIndex(stage);
  return i >= ANALYSIS_STEPS.length ? "Analysis completed" : ANALYSIS_STEPS[i].label;
}

export const ANALYSIS_STATUS: Record<AnalysisStatus, { label: string; tone: "neutral" | "accent" | "good" | "critical" }> = {
  not_started: { label: "Analysis not started", tone: "neutral" },
  running: { label: "Analysis running", tone: "accent" },
  completed: { label: "Analysis completed", tone: "good" },
  failed: { label: "Analysis failed", tone: "critical" },
};

export function analysisStatusInfo(status: AnalysisStatus | null | undefined) {
  return ANALYSIS_STATUS[status ?? "not_started"] ?? ANALYSIS_STATUS.not_started;
}

/** Elapsed wall-clock time since the job started (a real measurement, not an estimate). */
export function elapsedLabel(startedAt: string | null | undefined, now: number): string | null {
  if (!startedAt) return null;
  const start = Date.parse(startedAt);
  if (!Number.isFinite(start)) return null;
  const s = Math.max(0, Math.floor((now - start) / 1000));
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
}
