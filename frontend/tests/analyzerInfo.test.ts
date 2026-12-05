// Run with: npm test   (node --test; Node >= 23 strips TypeScript types natively)
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  LEGACY_REPORT_TEXT, formatDuration, formatUsage, isLegacyReport, providerModel, sourceLabel, validationInfo,
  validationSummary,
} from "../src/lib/analyzerInfo.ts";

const META = {
  provider: "openai", model: "gpt-4o-mini", response_model: "gpt-4o-mini-2024-07-18", temperature: 0.3,
  prompt_version: "2.0", started_at: "2026-12-04T05:51:43Z", generated_at: "2026-12-04T05:51:55Z",
  duration_seconds: 12.4, llm_duration_seconds: 11.9, usage: null, response_id: null, finish_reason: null,
  source: "executor", status: "completed" as const, validation_status: "passed" as const,
};

test("reports without metadata are shown as legacy, never with invented values", () => {
  assert.equal(isLegacyReport({}), true);
  assert.equal(isLegacyReport({ analyzer: undefined }), true);
  assert.equal(isLegacyReport({ analyzer: META }), false);
  assert.equal(LEGACY_REPORT_TEXT, "Legacy report — generation metadata unavailable.");
  assert.equal(validationInfo(undefined).label, "Not validated");
});

test("validation statuses map to labels and tones", () => {
  assert.deepEqual(
    ["passed", "passed_with_warnings", "failed"].map((s) => [validationInfo(s).label, validationInfo(s).tone]),
    [["Validation passed", "good"], ["Passed with warnings", "warn"], ["Validation failed", "critical"]],
  );
});

test("provider/model shows the resolved model version when it differs", () => {
  assert.equal(providerModel(META), "openai / gpt-4o-mini (gpt-4o-mini-2024-07-18)");
  assert.equal(providerModel({ ...META, response_model: null }), "openai / gpt-4o-mini");
});

test("token usage is formatted only when the provider returned it", () => {
  assert.equal(formatUsage(null), null);
  assert.equal(formatUsage({ input_tokens: null, output_tokens: null, total_tokens: null }), null);
  assert.equal(formatUsage({ input_tokens: 4500, output_tokens: 1800, total_tokens: 6300 }),
    "4,500 in · 1,800 out · 6,300 total");
});

test("durations and sources are human readable", () => {
  assert.equal(formatDuration(0.25), "250 ms");
  assert.equal(formatDuration(12.4), "12.4 s");
  assert.equal(formatDuration(125), "2 min 5 s");
  assert.equal(formatDuration(null), "—");
  assert.equal(sourceLabel("executor"), "Automatic (executor run)");
  assert.equal(sourceLabel("dashboard"), "Manual (dashboard)");
});

test("validation summary names the status and the validator version", () => {
  assert.equal(validationSummary("failed", "1.0"), "Validation Failed — Validator v1.0");
  assert.equal(validationSummary("passed", "1.1"), "Validation Passed — Validator v1.1");
  assert.equal(validationSummary("passed_with_warnings", "1.1"), "Validation Passed with Warnings — Validator v1.1");
  assert.equal(validationSummary(undefined, undefined), "Not validated");
  assert.equal(validationSummary("passed", null), "Validation Passed");
});
