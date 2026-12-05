// Run with: npm test   (node --test; Node >= 23 strips TypeScript types natively)
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_SELECTION, batchProgress, canSubmit, confirmationSummary, currentOperation, isBatchActive,
  pruneSelection, selectionBlocker, selectionLabel, toggleSelection,
} from "../src/lib/multiAnalysis.ts";

test("Selection toggles in order and is limited to five", () => {
  let s: string[] = [];
  for (const id of ["a", "b", "c", "d", "e", "f"]) s = toggleSelection(s, id);
  assert.deepEqual(s, ["a", "b", "c", "d", "e"]);
  assert.equal(MAX_SELECTION, 5);
  assert.equal(selectionLabel(s.length), "5 / 5 experiments selected");
  s = toggleSelection(s, "c");
  assert.deepEqual(s, ["a", "b", "d", "e"]);
  assert.equal(selectionLabel(3), "3 / 5 experiments selected");
});

test("An empty selection or a pending request cannot be submitted", () => {
  assert.equal(canSubmit([], false), false);
  assert.equal(canSubmit(["a"], false), true);
  assert.equal(canSubmit(["a"], true), false);          // duplicate submit while posting
  assert.equal(canSubmit(["a", "b", "c", "d", "e", "f"], false), false);
});

test("Running or ineligible experiments cannot be selected; selection is pruned on refresh", () => {
  assert.match(selectionBlocker({ analysis_status: "running", analysis_eligible: true }) ?? "", /already running/);
  assert.equal(selectionBlocker({ analysis_eligible: false, analysis_ineligible_reason: "still executing" }),
    "still executing");
  assert.equal(selectionBlocker({ analysis_eligible: true, analysis_status: "completed" }), null);
  assert.deepEqual(pruneSelection(["a", "x", "b", "a"], new Set(["a", "b"])), ["a", "b"]);
});

test("Progress counts only backend-completed experiments", () => {
  const exps = (statuses: string[]) => statuses.map((status) => ({ status })) as never;
  assert.deepEqual(batchProgress({ experiments: exps(["completed", "reused", "running", "pending"]) }),
    { done: 2, total: 4, label: "Progress: 2 / 4" });
  assert.equal(batchProgress({ experiments: exps(["failed", "pending"]) }).label, "Progress: 0 / 2");
});

test("Current operation comes from the persisted batch state", () => {
  assert.equal(currentOperation({ status: "running", message: "Analysing experiment 2 of 4: redis-partition — Generating individual RCA", stage: "generating_rca", error: null }),
    "Analysing experiment 2 of 4: redis-partition — Generating individual RCA");
  assert.equal(currentOperation({ status: "queued", message: null, stage: null, error: null }),
    "Initializing multi-experiment analysis");
  assert.equal(currentOperation({ status: "partially_failed", message: "x", stage: null, error: "1 of 3 failed" }),
    "1 of 3 failed");
  assert.equal(isBatchActive("running"), true);
  assert.equal(isBatchActive("interrupted"), false);
});

test("Confirmation summary distinguishes new, reused and regenerated reports", () => {
  const sel = [
    { id: "a", experiment_id: "a", rca_status: "missing" },
    { id: "b", experiment_id: "b", rca_status: "completed" },
    { id: "c", experiment_id: "c", rca_status: "completed" },
    { id: "d", experiment_id: "d", rca_status: "failed" },
  ] as const;
  const s = confirmationSummary([...sel], new Set(["c"]));
  assert.deepEqual([s.analyse, s.reuse, s.regenerate], [2, 1, 1]);
  assert.match(s.text, /^4 experiments: 2 new analyses, 1 regenerated, 1 existing report reused\./);
});
