import { History, RefreshCw, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { ValidationBadge } from "@/components/AnalyzerInfo";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Callout } from "@/components/ui/feedback";
import { useToast } from "@/components/ui/toast";
import { api } from "@/lib/api";
import { validationSummary } from "@/lib/analyzerInfo";
import { fmtTime } from "@/lib/format";
import type { RcaInfo, RevalidationResult, ValidationIssue } from "@/lib/types";

/**
 * "Re-validate Report": runs the current deterministic validator on the stored
 * report (POST /api/experiments/{id}/analysis/revalidate). Only the validation
 * metadata changes; the RCA text is never regenerated or modified.
 */
export function RevalidateReport({
  recordId, rca, onRevalidated,
}: {
  recordId: string;
  rca: Pick<RcaInfo, "validation" | "validation_status" | "validation_history" | "revalidated_at" | "analyzer">;
  onRevalidated?: (r: RevalidationResult) => void;
}) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [result, setResult] = useState<RevalidationResult>();

  const current = result?.validation ?? rca.validation;
  const status = result?.validation_status ?? rca.validation_status ?? current?.status;
  const version = current?.validator_version ?? rca.analyzer?.validator_version;
  const revalidatedAt = result?.revalidated_at ?? rca.revalidated_at;
  const history = result?.validation_history ?? rca.validation_history ?? [];

  const run = async () => {
    if (busy) return;
    setBusy(true);
    setError(undefined);
    try {
      const r = await api.revalidateReport(recordId);
      setResult(r);
      onRevalidated?.(r);
      toast({
        tone: r.validation_status === "failed" ? "error" : "success",
        title: validationSummary(r.validation_status, r.validator_version),
      });
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const findings: ValidationIssue[] = result ? [...result.validation.errors, ...result.validation.warnings] : [];

  return (
    <section aria-label="Report validation" className="mb-4 rounded-md border border-line bg-panel-2 px-3 py-2.5 text-[13px]">
      <div className="flex flex-wrap items-center gap-2">
        <ShieldCheck className="size-3.5 text-ink-3" />
        <span className="font-medium text-ink">{validationSummary(status, version)}</span>
        {status ? <ValidationBadge status={status} /> : null}
        <span className="text-[12px] text-ink-3">
          {revalidatedAt ? `Re-validated ${fmtTime(revalidatedAt, true)}`
            : current?.validated_at ? `Validated ${fmtTime(current.validated_at, true)}` : null}
        </span>
        <Button className="ml-auto" size="sm" variant="outline" loading={busy} onClick={run}
                title="Re-run the current validator on this report. The report is not regenerated.">
          {busy ? null : <RefreshCw className="size-3.5" />} {busy ? "Re-validating…" : "Re-validate Report"}
        </Button>
      </div>

      {error ? (
        <Callout className="mt-2" tone="critical" title="Re-validation did not complete">
          {error} The stored validation result is unchanged.
        </Callout>
      ) : null}

      {result ? (
        <div className="mt-2 space-y-1.5">
          <p className="text-[12px] text-ink-3">
            {result.previous_validation
              ? <>Previously: {validationSummary(result.previous_validation.status, result.previous_validation.validator_version)}. </>
              : <>Previously: not validated. </>}
            Validated the {result.validation.validated_text === "raw_llm_output" ? "original LLM output" : "stored report"} against
            the saved evidence; the report content was not changed.
          </p>
          {findings.length ? (
            <ul className="space-y-1">
              {findings.map((i, n) => (
                <li key={n} className="flex gap-2">
                  <Badge tone={i.severity === "error" ? "critical" : "warn"} className="h-fit">{i.severity}</Badge>
                  <span className="text-ink-2">{i.message}</span>
                </li>
              ))}
            </ul>
          ) : <p className="text-[12px] text-good">No errors or warnings.</p>}
        </div>
      ) : null}

      {history.length ? (
        <details className="mt-2">
          <summary className="flex cursor-pointer items-center gap-1 text-[12px] text-ink-3">
            <History className="size-3" /> Validation history ({history.length} earlier result{history.length === 1 ? "" : "s"})
          </summary>
          <ol className="mt-1.5 space-y-1 pl-4 text-[12px] text-ink-3">
            {[...history].reverse().map((h, n) => (
              <li key={n}>
                {validationSummary(h.status, h.validator_version)}
                {h.validated_at ? ` · validated ${fmtTime(h.validated_at, true)}` : ""}
                {` · replaced ${fmtTime(h.replaced_at, true)}`}
                {h.errors?.length ? ` · ${h.errors.length} error(s)` : ""}
                {h.note ? ` · ${h.note}` : ""}
              </li>
            ))}
          </ol>
        </details>
      ) : null}
    </section>
  );
}
