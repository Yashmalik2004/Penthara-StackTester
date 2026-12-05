/**
 * Presentation rules for Analyzer provenance and RCA validation.
 * Pure and dependency-free so it can be tested with `node --test`.
 */
// Type-only import: erased at runtime, so `node --test` never loads types.ts.
import type { AnalyzerMetadata, RcaInfo, TokenUsage, ValidationStatus } from "./types";

export const LEGACY_REPORT_TEXT = "Legacy report — generation metadata unavailable.";

export type InfoTone = "good" | "warn" | "critical" | "neutral";

export const VALIDATION_STATUS: Record<ValidationStatus, { label: string; tone: InfoTone; description: string }> = {
  passed: {
    label: "Validation passed", tone: "good",
    description: "No contradictions with the measured results were found.",
  },
  passed_with_warnings: {
    label: "Passed with warnings", tone: "warn",
    description: "No direct contradictions, but some statements could not be traced to the evidence.",
  },
  failed: {
    label: "Validation failed", tone: "critical",
    description: "The narrative contradicts the measured results. Trust the deterministic tables, not the conflicting text.",
  },
};

export function validationInfo(status: string | null | undefined) {
  if (!status) return { label: "Not validated", tone: "neutral" as InfoTone, description: LEGACY_REPORT_TEXT };
  return VALIDATION_STATUS[status as ValidationStatus]
    ?? { label: status, tone: "neutral" as InfoTone, description: "" };
}

/** "Validation Failed — Validator v1.0" / "Not validated". */
export function validationSummary(
  status: string | null | undefined, validatorVersion: string | null | undefined,
): string {
  if (!status) return "Not validated";
  const label = { passed: "Validation Passed", passed_with_warnings: "Validation Passed with Warnings",
    failed: "Validation Failed" }[status] ?? `Validation ${status}`;
  return validatorVersion ? `${label} — Validator v${validatorVersion}` : label;
}

/** A report generated before provenance was recorded (prompt v1 / imported files). */
export function isLegacyReport(rca: Pick<RcaInfo, "analyzer"> | null | undefined): boolean {
  return !rca?.analyzer;
}

export function providerModel(meta: AnalyzerMetadata): string {
  const base = [meta.provider, meta.model].filter(Boolean).join(" / ") || "unknown";
  return meta.response_model && meta.response_model !== meta.model
    ? `${base} (${meta.response_model})`
    : base;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  if (seconds < 1) return `${Math.round(seconds * 1000)} ms`;
  if (seconds < 90) return `${seconds.toFixed(1)} s`;
  return `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`;
}

/** "4,500 in · 1,800 out · 6,300 total", or null when the provider returned no usage. */
export function formatUsage(usage: TokenUsage | null | undefined): string | null {
  if (!usage) return null;
  const n = (v: number | null) => (v == null ? "—" : v.toLocaleString("en-US"));
  if (usage.input_tokens == null && usage.output_tokens == null && usage.total_tokens == null) return null;
  return `${n(usage.input_tokens)} in · ${n(usage.output_tokens)} out · ${n(usage.total_tokens)} total`;
}

export function sourceLabel(source: string | null | undefined): string {
  switch (source) {
    case "executor": return "Automatic (executor run)";   // reports created before analysis became explicit
    case "dashboard": return "Manual (dashboard)";
    case "cli": return "Explicit (run_executor.py --analyze)";
    case "file": return "Imported report file";
    default: return source || "—";
  }
}
