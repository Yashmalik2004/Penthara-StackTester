import { CheckCircle2, Circle, Download, FileText, Layers, Loader2, RotateCcw, XCircle } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { ValidationBadge } from "@/components/AnalyzerInfo";
import { Markdown } from "@/components/Markdown";
import { ClassificationBadge } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/dialog";
import { Callout, EmptyState, ErrorState } from "@/components/ui/feedback";
import { useToast } from "@/components/ui/toast";
import { api } from "@/lib/api";
import { fmtRelative, fmtTime } from "@/lib/format";
import { analysisStatusInfo } from "@/lib/analysisState";
import { useApi } from "@/lib/hooks";
import { extractSection } from "@/lib/markdown";
import {
  BATCH_STATUS, ITEM_STATUS, MAX_SELECTION, batchProgress, canSubmit, confirmationSummary, currentOperation,
  isBatchActive, selectionBlocker, selectionLabel, toggleSelection,
} from "@/lib/multiAnalysis";
import type { BatchExperiment, BatchView, ExperimentSummary } from "@/lib/types";
import { cn } from "@/lib/utils";

const POLL_MS = 1500;

/**
 * Multi-experiment mode of the Resilience Analysis Agent tab: select up to five
 * experiments, analyse them one after another (backend), then show the
 * individual reports and one consolidated report. All progress comes from the
 * persisted batch (GET /api/analysis-batches/{id}), so it survives navigation
 * and browser refresh.
 */
export function MultiAnalysis({
  experiments, selected, onSelectedChange, onViewRca, onExperimentsChanged,
}: {
  experiments: ExperimentSummary[] | undefined;
  selected: string[];
  onSelectedChange: (ids: string[]) => void;
  onViewRca: (recordId: string) => void;
  onExperimentsChanged: () => void;
}) {
  const toast = useToast();
  const [params, setParams] = useSearchParams();
  const batchId = params.get("batch");
  const batches = useApi(api.batches, []);
  const [regenerate, setRegenerate] = useState<Set<string>>(new Set());
  const [confirm, setConfirm] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const submitRef = useRef(false);   // synchronous guard against double submission

  const openBatch = (id: string | null) => {
    const next = new URLSearchParams(params);
    if (id) next.set("batch", id);
    else next.delete("batch");
    setParams(next, { replace: true });
  };

  // After a refresh without ?batch=, re-attach to a batch that is still running.
  const activeBatch = batches.data?.find((b) => isBatchActive(b.status));
  useEffect(() => {
    if (!batchId && activeBatch) openBatch(activeBatch.batch_id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [batchId, activeBatch?.batch_id]);

  const byId = useMemo(() => new Map((experiments ?? []).map((e) => [e.id, e])), [experiments]);
  const chosen = selected.map((id) => byId.get(id)).filter((e): e is ExperimentSummary => !!e);
  const busy = submitting || !!activeBatch;
  const summary = confirmationSummary(chosen, regenerate);

  const submit = async () => {
    if (submitRef.current || !canSubmit(selected, busy)) return;
    submitRef.current = true;
    setSubmitting(true);
    try {
      const b = await api.startBatch(selected, selected.filter((id) => regenerate.has(id)));
      setConfirm(false);
      openBatch(b.batch_id);
      batches.reload();
      onExperimentsChanged();
    } catch (e) {
      toast({ tone: "error", title: "Could not start multi-experiment analysis", description: (e as Error).message });
      batches.reload();
      onExperimentsChanged();
    } finally {
      submitRef.current = false;
      setSubmitting(false);
    }
  };

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader
          title="Select experiments"
          description={`Up to ${MAX_SELECTION} completed experiments, analysed one after another from their own saved evidence.`}
          icon={<Layers className="size-4" />}
          actions={<Badge tone={selected.length ? "accent" : "neutral"}>{selectionLabel(selected.length)}</Badge>}
        />
        <CardBody className="space-y-3">
          {!experiments?.length ? (
            <EmptyState title="No completed experiments" description="Run experiments with the Resilience Test Executor first." />
          ) : (
            <ul className="divide-y divide-line rounded-md border border-line" aria-label="Experiments">
              {experiments.map((e) => (
                <SelectableRow
                  key={e.id}
                  exp={e}
                  checked={selected.includes(e.id)}
                  limitReached={selected.length >= MAX_SELECTION}
                  regenerate={regenerate.has(e.id)}
                  onToggle={() => onSelectedChange(toggleSelection(selected, e.id))}
                  onRegenerate={(on) => setRegenerate((s) => {
                    const n = new Set(s);
                    if (on) n.add(e.id);
                    else n.delete(e.id);
                    return n;
                  })}
                />
              ))}
            </ul>
          )}
          {activeBatch ? (
            <Callout tone="accent" title="A multi-experiment analysis is running">
              Wait for {activeBatch.batch_id} to finish before starting another one.
            </Callout>
          ) : null}
          <div className="flex flex-wrap items-center gap-3">
            <Button
              variant="primary"
              disabled={!canSubmit(selected, busy)}
              loading={submitting}
              onClick={() => setConfirm(true)}
            >
              Start Analysis for All Selected Experiments
            </Button>
            {selected.length ? (
              <button type="button" className="text-[13px] text-ink-3 hover:text-ink" onClick={() => onSelectedChange([])}>
                Clear selection
              </button>
            ) : null}
          </div>
        </CardBody>
      </Card>

      <ConfirmDialog
        open={confirm}
        onOpenChange={(o) => !submitting && setConfirm(o)}
        title="Start multi-experiment analysis?"
        description={summary.text}
        confirmLabel="Start analysis"
        busy={submitting}
        onConfirm={submit}
      >
        <ol className="list-decimal space-y-1 pl-5 text-[13px] text-ink-2">
          {chosen.map((e) => (
            <li key={e.id}>
              <span className="font-mono text-ink">{e.experiment_id}</span>{" "}
              <span className="text-ink-3">
                {e.rca_status !== "completed" ? "— new analysis" : regenerate.has(e.id) ? "— regenerate report" : "— reuse existing report"}
              </span>
            </li>
          ))}
        </ol>
        <p className="mt-3 text-[12px] text-ink-3">No experiment is re-run and no fault is injected.</p>
      </ConfirmDialog>

      {batchId ? (
        <BatchPanel
          batchId={batchId}
          onViewRca={onViewRca}
          onFinished={() => {
            batches.reload();
            onExperimentsChanged();
          }}
          onClose={() => openBatch(null)}
        />
      ) : null}

      <RecentBatches batches={batches.data} current={batchId} onOpen={openBatch} />
    </div>
  );
}

function SelectableRow({
  exp, checked, limitReached, regenerate, onToggle, onRegenerate,
}: {
  exp: ExperimentSummary;
  checked: boolean;
  limitReached: boolean;
  regenerate: boolean;
  onToggle: () => void;
  onRegenerate: (on: boolean) => void;
}) {
  const blocker = selectionBlocker(exp);
  const disabled = !!blocker || (!checked && limitReached);
  const hasReport = exp.rca_status === "completed";
  const status = analysisStatusInfo(exp.analysis_status);
  const id = `sel-${exp.id}`;
  return (
    <li className={cn("flex flex-col gap-2 px-3 py-2.5 sm:flex-row sm:items-center", disabled && !checked && "opacity-60")}>
      <label htmlFor={id} className={cn("flex min-w-0 flex-1 items-start gap-3", disabled ? "cursor-not-allowed" : "cursor-pointer")}>
        <input
          id={id}
          type="checkbox"
          className="mt-1 size-4 accent-[var(--color-accent,#6366f1)]"
          checked={checked}
          disabled={disabled}
          onChange={onToggle}
        />
        <span className="min-w-0">
          <span className="block truncate font-mono text-[13px] text-ink">{exp.experiment_id}</span>
          <span className="block text-[12px] text-ink-3">
            {exp.target_service} · {exp.fault_type} · {fmtTime(exp.started_at)}
            {blocker ? ` · ${blocker}` : !checked && limitReached ? ` · limit of ${MAX_SELECTION} reached` : ""}
            {!blocker && exp.evidence_saved === false ? " · evidence not saved at execution (read from Docker)" : ""}
          </span>
        </span>
      </label>
      <div className="flex shrink-0 items-center gap-2 pl-7 sm:pl-0">
        <Badge tone={hasReport ? "good" : status.tone}>{hasReport ? "RCA available" : status.label}</Badge>
        {checked && hasReport ? (
          <select
            aria-label={`Existing report for ${exp.experiment_id}`}
            className="rounded border border-line bg-panel-2 px-1.5 py-0.5 text-[12px] text-ink"
            value={regenerate ? "regenerate" : "reuse"}
            onChange={(e) => onRegenerate(e.target.value === "regenerate")}
          >
            <option value="reuse">Reuse existing RCA</option>
            <option value="regenerate">Regenerate RCA</option>
          </select>
        ) : null}
      </div>
    </li>
  );
}

function BatchPanel({
  batchId, onViewRca, onFinished, onClose,
}: {
  batchId: string;
  onViewRca: (recordId: string) => void;
  onFinished: () => void;
  onClose: () => void;
}) {
  const toast = useToast();
  const [polling, setPolling] = useState(true);
  const batch = useApi(() => api.batch(batchId), [batchId], { intervalMs: polling ? POLL_MS : undefined });
  const [retrying, setRetrying] = useState(false);
  const b = batch.data;
  const active = isBatchActive(b?.status);
  const wasActive = useRef<boolean | null>(null);

  useEffect(() => setPolling(true), [batchId]);
  useEffect(() => {
    if (!b) return;
    if (!active) setPolling(false);
    if (wasActive.current && !active) {
      onFinished();
      if (b.status === "completed") toast({ tone: "success", title: "Multi-experiment analysis completed" });
      else toast({ tone: "error", title: `Multi-experiment analysis ${BATCH_STATUS[b.status].label.toLowerCase()}`, description: b.error ?? undefined });
    }
    wasActive.current = active;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [b?.status, b?.updated_at]);

  const retry = async () => {
    if (retrying) return;
    setRetrying(true);
    try {
      await api.retryBatch(batchId);
      wasActive.current = true;
      setPolling(true);
      batch.reload();
      onFinished();
    } catch (e) {
      toast({ tone: "error", title: "Could not retry", description: (e as Error).message });
    } finally {
      setRetrying(false);
    }
  };

  if (batch.error && !b) return <ErrorState error={batch.error} onRetry={batch.reload} />;
  if (!b) return null;
  const progress = batchProgress(b);
  const status = BATCH_STATUS[b.status];
  const op = currentOperation(b);

  return (
    <>
      <Card>
        <CardHeader
          title="Multi-experiment analysis"
          description={<span className="font-mono">{b.batch_id} · started {fmtRelative(b.started_at ?? b.created_at)}{b.attempts > 1 ? ` · attempt ${b.attempts}` : ""}</span>}
          icon={active ? <Loader2 className="size-4 animate-spin" /> : <Layers className="size-4" />}
          actions={
            <div className="flex items-center gap-2">
              <Badge tone={status.tone}>{status.label}</Badge>
              <Button size="sm" variant="ghost" onClick={onClose}>Close</Button>
            </div>
          }
        />
        <CardBody className="space-y-3">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[13px]">
            <span className="font-medium tabular-nums text-ink">{progress.label}</span>
            {b.progress.failed ? <span className="text-critical">{b.progress.failed} failed</span> : null}
            {op ? <span className={cn("text-ink-2", active && "animate-pulse")} aria-live="polite">{op}</span> : null}
          </div>
          <ol className="divide-y divide-line rounded-md border border-line">
            {b.experiments.map((item, i) => (
              <BatchItemRow key={item.record_id} item={item} index={i} current={b.current_record_id === item.record_id} />
            ))}
            <li className="flex items-center gap-3 px-3 py-2 text-[13px]">
              <ItemIcon status={consolidatedItemStatus(b)} />
              <span className="flex-1 text-ink">Consolidated report</span>
              <span className="text-[12px] text-ink-3">
                {b.consolidated?.status === "running" ? op : b.consolidated?.status === "completed" ? "Completed"
                  : b.consolidated?.status === "failed" ? "Failed" : "Starts after every individual RCA succeeds"}
              </span>
            </li>
          </ol>
          {b.can_retry ? (
            <Callout tone="warn" title="Some work did not finish">
              <p>{b.error}</p>
              <p className="mt-1">Retry analyses only the failed or unfinished experiments; successful reports are kept and are not regenerated.</p>
              <Button className="mt-2" size="sm" variant="outline" loading={retrying} onClick={retry}>
                <RotateCcw className="size-3.5" /> Retry failed items
              </Button>
            </Callout>
          ) : null}
        </CardBody>
      </Card>

      <IndividualReports batch={b} onViewRca={onViewRca} />
      <ConsolidatedReport batch={b} />
    </>
  );
}

function consolidatedItemStatus(b: BatchView): "pending" | "running" | "completed" | "failed" {
  const s = b.consolidated?.status;
  return s === "running" || s === "completed" || s === "failed" ? s : "pending";
}

function ItemIcon({ status }: { status: string }) {
  if (status === "running") return <Loader2 className="size-4 animate-spin text-accent" aria-label="Running" />;
  if (status === "completed" || status === "reused") return <CheckCircle2 className="size-4 text-good" aria-label="Completed" />;
  if (status === "failed") return <XCircle className="size-4 text-critical" aria-label="Failed" />;
  return <Circle className="size-4 text-ink-3" aria-label="Pending" />;
}

function BatchItemRow({ item, index, current }: { item: BatchExperiment; index: number; current: boolean }) {
  const info = ITEM_STATUS[item.status];
  return (
    <li className={cn("px-3 py-2 text-[13px]", current && "bg-panel-2")}>
      <div className="flex items-center gap-3">
        <ItemIcon status={item.status} />
        <span className="w-5 text-ink-3 tabular-nums">{index + 1}.</span>
        <span className="min-w-0 flex-1 truncate font-mono text-ink">{item.experiment_id}</span>
        <span className="hidden text-[12px] text-ink-3 sm:inline">{item.target_service} · {item.fault_type}</span>
        <Badge tone={info.tone}>{info.label}</Badge>
      </div>
      {item.status === "failed" && item.error ? (
        <p className="mt-1 pl-14 text-[12px] text-critical">{item.error}</p>
      ) : null}
    </li>
  );
}

function IndividualReports({ batch, onViewRca }: { batch: BatchView; onViewRca: (id: string) => void }) {
  return (
    <Card>
      <CardHeader title="Individual Experiment Reports" description="Each experiment keeps its own RCA report; the consolidated report never replaces them." icon={<FileText className="size-4" />} />
      <CardBody className="overflow-x-auto p-0">
        <table className="w-full text-[13px]">
          <thead className="text-left text-[12px] text-ink-3">
            <tr className="border-b border-line">
              <th className="px-3 py-2 font-medium">Experiment</th>
              <th className="px-3 py-2 font-medium">Target</th>
              <th className="px-3 py-2 font-medium">Fault</th>
              <th className="px-3 py-2 text-right font-medium">Score</th>
              <th className="px-3 py-2 font-medium">Classification</th>
              <th className="px-3 py-2 font-medium">Status</th>
              <th className="px-3 py-2" />
            </tr>
          </thead>
          <tbody>
            {batch.experiments.map((item) => {
              const ready = item.status === "completed" || item.status === "reused";
              return (
                <tr key={item.record_id} className="border-b border-line last:border-0">
                  <td className="px-3 py-2 font-mono text-ink">{item.experiment_id}</td>
                  <td className="px-3 py-2">{item.target_service}</td>
                  <td className="px-3 py-2">{item.fault_type}</td>
                  <td className="px-3 py-2 text-right tabular-nums">{item.overall_score ?? "—"}</td>
                  <td className="px-3 py-2"><ClassificationBadge value={item.classification} /></td>
                  <td className="px-3 py-2">
                    <div className="flex items-center gap-1.5">
                      <Badge tone={ITEM_STATUS[item.status].tone}>{ITEM_STATUS[item.status].label}</Badge>
                      {ready && item.validation_status ? <ValidationBadge status={item.validation_status} /> : null}
                    </div>
                  </td>
                  <td className="px-3 py-2 text-right">
                    <Button size="sm" variant="outline" disabled={!ready} onClick={() => onViewRca(item.record_id)}>
                      View RCA
                    </Button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </CardBody>
    </Card>
  );
}

const CONSOLIDATED_HIGHLIGHTS: [string, string][] = [
  ["Summary", "1. Executive Summary"],
  ["Overall findings", "11. Cross-Experiment Findings"],
  ["Common failure patterns", "6. Common Failure Patterns"],
  ["Prioritised recommendations", "12. Prioritised Recommendations"],
];

function ConsolidatedReport({ batch }: { batch: BatchView }) {
  const c = batch.consolidated;
  const md = c?.status === "completed" ? c.rca_markdown ?? "" : "";
  return (
    <Card>
      <CardHeader
        title="Consolidated Resilience Analysis"
        description={c?.status === "completed"
          ? `Generated ${fmtTime(c.generated_at)} · ${c.analyzer?.provider ?? "?"}/${c.analyzer?.model ?? "?"} · consolidated prompt v${c.analyzer?.prompt_version ?? "?"}`
          : "Generated by the Resilience Analysis Agent from the individual reports once every selected experiment has a successful RCA."}
        icon={<Layers className="size-4" />}
        actions={c?.status === "completed" ? (
          <div className="flex items-center gap-2">
            <ValidationBadge status={c.validation_status} />
            {c.report_id ? (
              <a href={api.reportDownloadUrl(c.report_id)} download>
                <Button size="sm" variant="outline"><Download className="size-3.5" /> Download Markdown</Button>
              </a>
            ) : null}
          </div>
        ) : null}
      />
      <CardBody className="space-y-4">
        {c?.status !== "completed" ? (
          c?.status === "failed" ? (
            <Callout tone="critical" title="Consolidated report failed">{c.error ?? "Unknown error."} Individual reports are kept; use Retry to generate it again.</Callout>
          ) : (
            <EmptyState
              title={c?.status === "running" ? "Generating consolidated report…" : "Not generated yet"}
              description={c?.reason ?? "Waiting for the individual analyses."}
            />
          )
        ) : (
          <>
            <div>
              <h4 className="mb-1 text-[12px] font-medium uppercase tracking-wide text-ink-3">Experiments included</h4>
              <div className="flex flex-wrap gap-1.5">
                {(c.experiment_ids ?? batch.experiments.map((e) => e.experiment_id)).map((id) => (
                  <Badge key={id} tone="neutral" className="font-mono">{id}</Badge>
                ))}
              </div>
            </div>
            {c.validation?.warnings?.length || c.validation?.errors?.length ? (
              <Callout tone={c.validation_status === "failed" ? "critical" : "warn"} title="Validation findings">
                <ul className="list-disc pl-5">
                  {[...(c.validation?.errors ?? []), ...(c.validation?.warnings ?? [])].map((i, n) => <li key={n}>{i.message}</li>)}
                </ul>
              </Callout>
            ) : null}
            {CONSOLIDATED_HIGHLIGHTS.map(([label, heading]) => {
              const body = extractSection(md, heading);
              return body ? (
                <section key={heading}>
                  <h4 className="mb-1 text-[12px] font-medium uppercase tracking-wide text-ink-3">{label}</h4>
                  <Markdown>{body}</Markdown>
                </section>
              ) : null;
            })}
            <details className="rounded-md border border-line bg-panel-2 px-3 py-2">
              <summary className="cursor-pointer text-[13px] text-ink-2">Full consolidated report (14 sections)</summary>
              <div className="mt-3"><Markdown>{md}</Markdown></div>
            </details>
          </>
        )}
      </CardBody>
    </Card>
  );
}

function RecentBatches({ batches, current, onOpen }: { batches: BatchView[] | undefined; current: string | null; onOpen: (id: string) => void }) {
  if (!batches?.length) return null;
  return (
    <Card>
      <CardHeader title="Previous multi-experiment analyses" />
      <CardBody className="p-0">
        <ul className="divide-y divide-line">
          {batches.slice(0, 10).map((b) => (
            <li key={b.batch_id} className={cn("flex items-center gap-3 px-3 py-2 text-[13px]", b.batch_id === current && "bg-panel-2")}>
              <span className="font-mono text-ink">{b.batch_id}</span>
              <span className="flex-1 truncate text-ink-3">{b.experiments.map((e) => e.experiment_id).join(", ")}</span>
              <span className="text-[12px] text-ink-3">{fmtRelative(b.created_at)}</span>
              <Badge tone={BATCH_STATUS[b.status].tone}>{BATCH_STATUS[b.status].label}</Badge>
              <Button size="sm" variant="ghost" onClick={() => onOpen(b.batch_id)} disabled={b.batch_id === current}>Open</Button>
            </li>
          ))}
        </ul>
      </CardBody>
    </Card>
  );
}
