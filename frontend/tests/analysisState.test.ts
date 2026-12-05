// Run with: npm test   (node --test; Node >= 23 strips TypeScript types natively)
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  ANALYSIS_STEPS, analysisPhase, analysisStatusInfo, currentStepMessage, elapsedLabel, stepIndex, stepStates,
} from "../src/lib/analysisState.ts";

test("Ready: a completed experiment without an RCA waits for Start Analysis", () => {
  assert.equal(analysisPhase({ status: "not_started", canAnalyze: true }), "ready");
  assert.equal(analysisStatusInfo("not_started").label, "Analysis not started");
  assert.equal(analysisStatusInfo(undefined).label, "Analysis not started");
  // Not analysable (e.g. still executing, or imported without configuration) is not "ready".
  assert.equal(analysisPhase({ status: "not_started", canAnalyze: false }), "unavailable");
});

test("Running: a live job or a stored running status shows the working state", () => {
  assert.equal(analysisPhase({ status: "not_started", canAnalyze: true, job: { status: "queued" } }), "running");
  assert.equal(analysisPhase({ status: "failed", canAnalyze: true, job: { status: "running" } }), "running");
  assert.equal(analysisPhase({ status: "running", canAnalyze: false }), "running");
  assert.equal(analysisStatusInfo("running").label, "Analysis running");
});

test("Completed and Failed follow the job first, then the stored status", () => {
  assert.equal(analysisPhase({ status: "not_started", canAnalyze: true, job: { status: "completed" } }), "completed");
  assert.equal(analysisPhase({ status: "completed", canAnalyze: false }), "completed");
  assert.equal(analysisStatusInfo("completed").label, "Analysis completed");
  assert.equal(analysisPhase({ status: "not_started", canAnalyze: true, job: { status: "failed" } }), "failed");
  assert.equal(analysisPhase({ status: "failed", canAnalyze: true }), "failed");
  assert.equal(analysisStatusInfo("failed").label, "Analysis failed");
});

test("step messages are the backend stages, in order", () => {
  assert.deepEqual(ANALYSIS_STEPS.map((s) => s.label), [
    "Initializing analysis...",
    "Loading experiment evidence...",
    "Evaluating metrics and recovery behaviour...",
    "Examining logs and health checks...",
    "Generating root-cause analysis...",
    "Validating the report...",
    "Saving analysis results...",
  ]);
  assert.equal(currentStepMessage("queued"), "Initializing analysis...");
  assert.equal(currentStepMessage("generating_rca"), "Generating root-cause analysis...");
  assert.equal(currentStepMessage("completed"), "Analysis completed");
});

test("a step is only marked done once a later stage has actually started", () => {
  assert.deepEqual(stepStates("initializing", "running"),
    ["active", "pending", "pending", "pending", "pending", "pending", "pending"]);
  assert.deepEqual(stepStates("generating_rca", "running"),
    ["done", "done", "done", "done", "active", "pending", "pending"]);
  assert.deepEqual(stepStates("generating_rca", "failed"),
    ["done", "done", "done", "done", "failed", "pending", "pending"]);
  assert.ok(stepStates("saving", "completed").every((s) => s === "done"));
  assert.equal(stepIndex("unknown_stage"), 0);
});

test("elapsed time is measured, never estimated", () => {
  const start = "2026-12-05T10:00:00+00:00";
  assert.equal(elapsedLabel(start, Date.parse(start) + 42_000), "42s");
  assert.equal(elapsedLabel(start, Date.parse(start) + 125_000), "2m 5s");
  assert.equal(elapsedLabel(null, Date.now()), null);
});
