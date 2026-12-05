/**
 * Selection and progress rules for multi-experiment analysis on the
 * Resilience Analysis Agent tab. Pure and dependency-free so it can be tested
 * with `node --test`.
 *
 * Progress is derived only from the persisted batch the backend returns
 * (per-experiment statuses and the current stage); there are no time-based
 * percentages.
 */
// Type-only imports: erased at runtime, so `node --test` never loads types.ts.
import type { BatchItemStatus, BatchStatus, BatchView, ExperimentSummary } from "./types";

export const MAX_SELECTION = 5;

/** Why an experiment cannot be selected, or null when it can. */
export function selectionBlocker(
  e: Pick<ExperimentSummary, "analysis_eligible" | "analysis_ineligible_reason" | "analysis_status" | "evidence_saved"> & {
    source?: string;
  },
): string | null {
  if (e.analysis_status === "running") return "Analysis is already running for this experiment.";
  if (e.analysis_eligible === false) return e.analysis_ineligible_reason || "Not eligible for analysis.";
  return null;
}

/** Toggle one id, keeping selection order and never exceeding MAX_SELECTION. */
export function toggleSelection(selected: string[], id: string, max = MAX_SELECTION): string[] {
  if (selected.includes(id)) return selected.filter((x) => x !== id);
  if (selected.length >= max) return selected;
  return [...selected, id];
}

/** Keep only ids that are still selectable (e.g. after a refresh), preserving order. */
export function pruneSelection(selected: string[], selectable: Set<string>, max = MAX_SELECTION): string[] {
  return selected.filter((id, i) => selectable.has(id) && selected.indexOf(id) === i).slice(0, max);
}

export function selectionLabel(count: number, max = MAX_SELECTION): string {
  return `${count} / ${max} experiment${max === 1 ? "" : "s"} selected`;
}

export function canSubmit(selected: string[], busy: boolean, max = MAX_SELECTION): boolean {
  return !busy && selected.length >= 1 && selected.length <= max;
}

export const isBatchActive = (s: BatchStatus | undefined | null): boolean => s === "queued" || s === "running";

export const ITEM_STATUS: Record<BatchItemStatus, { label: string; tone: "neutral" | "accent" | "good" | "critical" }> = {
  pending: { label: "Pending", tone: "neutral" },
  running: { label: "Running", tone: "accent" },
  completed: { label: "Completed", tone: "good" },
  reused: { label: "Completed (existing report)", tone: "good" },
  failed: { label: "Failed", tone: "critical" },
};

export const BATCH_STATUS: Record<BatchStatus, { label: string; tone: "neutral" | "accent" | "good" | "warn" | "critical" }> = {
  queued: { label: "Queued", tone: "neutral" },
  running: { label: "Running", tone: "accent" },
  completed: { label: "Completed", tone: "good" },
  partially_failed: { label: "Partially failed", tone: "warn" },
  failed: { label: "Failed", tone: "critical" },
  interrupted: { label: "Interrupted", tone: "warn" },
};

/** "Progress: done / total" — counts only experiments the backend marked completed (or reused). */
export function batchProgress(b: Pick<BatchView, "experiments">): { done: number; total: number; label: string } {
  const total = b.experiments.length;
  const done = b.experiments.filter((i) => i.status === "completed" || i.status === "reused").length;
  return { done, total, label: `Progress: ${done} / ${total}` };
}

/** The current-operation message, straight from the backend's persisted stage/message. */
export function currentOperation(b: Pick<BatchView, "status" | "message" | "stage" | "error">): string | null {
  if (isBatchActive(b.status)) return b.message || "Initializing multi-experiment analysis";
  if (b.status === "completed") return "Multi-experiment analysis completed";
  return b.error || b.message || null;
}

/** Summary for the confirmation dialog. */
export function confirmationSummary(
  selected: Pick<ExperimentSummary, "id" | "experiment_id" | "rca_status">[],
  regenerate: Set<string>,
): { analyse: number; reuse: number; regenerate: number; text: string } {
  let analyse = 0;
  let reuse = 0;
  let regen = 0;
  for (const e of selected) {
    if (e.rca_status !== "completed") analyse++;
    else if (regenerate.has(e.id)) regen++;
    else reuse++;
  }
  const parts = [`${analyse} new analys${analyse === 1 ? "is" : "es"}`];
  if (regen) parts.push(`${regen} regenerated`);
  if (reuse) parts.push(`${reuse} existing report${reuse === 1 ? "" : "s"} reused`);
  return {
    analyse, reuse, regenerate: regen,
    text: `${selected.length} experiment${selected.length === 1 ? "" : "s"}: ${parts.join(", ")}. ` +
      "They are analysed one after another, then one consolidated report is generated.",
  };
}
