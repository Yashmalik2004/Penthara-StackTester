/**
 * Plan lifecycle rules shared by Plan history and the plan detail card.
 * Pure and dependency-free so it can be tested with `node --test`.
 *
 * Stored statuses: generating → draft (generation completed, awaiting approval)
 * → approved → executed; or generating → failed / cancelled.
 */
export type PlanStatus = "generating" | "draft" | "approved" | "executed" | "failed" | "cancelled";

export type PlanStatusTone = "accent" | "neutral" | "good" | "critical";

export interface PlanStatusInfo {
  label: string;
  /** Short explanation shown as a tooltip. */
  hint: string;
  tone: PlanStatusTone;
}

export const PLAN_STATUS: Record<PlanStatus, PlanStatusInfo> = {
  generating: { label: "Generating", hint: "The Resilience Planning Agent is generating this plan.", tone: "accent" },
  draft: { label: "Draft", hint: "Generation completed. Review and approve the plan.", tone: "neutral" },
  approved: { label: "Approved", hint: "Generation completed and the plan is approved.", tone: "good" },
  executed: { label: "Executed", hint: "Generation completed and the plan has been executed.", tone: "accent" },
  failed: { label: "Failed", hint: "Plan generation failed.", tone: "critical" },
  cancelled: { label: "Cancelled", hint: "Plan generation was cancelled.", tone: "neutral" },
};

export function planStatusInfo(status: string): PlanStatusInfo {
  return PLAN_STATUS[status as PlanStatus] ?? { label: status, hint: "", tone: "neutral" };
}

/** True once the Resilience Planning Agent finished successfully (draft, approved or executed). */
export function isGenerated(status: string): boolean {
  return status === "draft" || status === "approved" || status === "executed";
}

export interface PlanActionState {
  /** Another operation on this plan is in flight (cancel/delete/approve/execute). */
  busy?: boolean;
  /** An execution of this plan is currently running. */
  executing?: boolean;
}

export interface PlanActions {
  cancel: boolean;
  delete: boolean;
  approve: boolean;
  execute: boolean;
  /** Why delete is unavailable, for the tooltip. */
  deleteHint: string;
}

export function planActions(status: string, state: PlanActionState = {}): PlanActions {
  const { busy = false, executing = false } = state;
  const generating = status === "generating";
  return {
    cancel: generating && !busy,
    delete: !generating && !executing && !busy,
    approve: status === "draft" && !busy,
    execute: (status === "approved" || status === "executed") && !executing && !busy,
    deleteHint: generating
      ? "Cancel the generation before deleting this plan"
      : executing
        ? "An execution of this plan is in progress"
        : busy ? "Another operation is in progress" : "Delete this plan",
  };
}

/** One-line error for a list row: first line, capped in length. */
export function shortError(error: string | null | undefined, max = 90): string | null {
  if (!error) return null;
  const line = error.split("\n")[0].trim();
  return line.length > max ? `${line.slice(0, max - 1)}…` : line;
}
