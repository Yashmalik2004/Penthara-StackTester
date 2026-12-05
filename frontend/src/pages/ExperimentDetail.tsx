import { ArrowLeft, CheckCircle2, Download, HeartPulse, ShieldHalf, XCircle } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { Link, useLocation, useParams } from "react-router";
import { AnalysisWorkflow } from "@/components/AnalysisWorkflow";
import { AnalyzerInfo, ValidationBadge } from "@/components/AnalyzerInfo";
import { RevalidateReport } from "@/components/RevalidateReport";
import { Markdown } from "@/components/Markdown";
import { MetricsTable } from "@/components/MetricsTable";
import { PageHeader } from "@/components/PageHeader";
import { ResilienceBreakdown } from "@/components/ResilienceBreakdown";
import { LatencyChart } from "@/components/charts/LatencyChart";
import { ClassificationBadge, HealthBadge } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { Callout, EmptyState, ErrorState, Skeleton } from "@/components/ui/feedback";
import { useToast } from "@/components/ui/toast";
import { api } from "@/lib/api";
import { fmtMs, fmtPct, fmtScore, fmtSec, fmtTime, humanize } from "@/lib/format";
import { useApi } from "@/lib/hooks";
import type { ExperimentDetail as Detail, ProbeCycle } from "@/lib/types";
import { useJob } from "@/lib/useJob";

export default function ExperimentDetail() {
  const { id = "" } = useParams();
  const detail = useApi(() => api.experiment(id), [id]);
  const d = detail.data;

  return (
    <>
      <Link to="/experiments" className="mb-3 inline-flex items-center gap-1 text-xs text-ink-3 hover:text-ink">
        <ArrowLeft className="size-3.5" /> Experiments
      </Link>
      {detail.error ? <ErrorState error={detail.error} onRetry={detail.reload} /> : null}
      {!d && detail.loading ? <Skeleton className="h-96" /> : null}
      {d ? <DetailView d={d} reload={detail.reload} /> : null}
    </>
  );
}

function DetailView({ d, reload }: { d: Detail; reload: () => void }) {
  const r = d.result;
  const m = r.metrics;
  const ra = r.resilience_assessment;
  const location = useLocation();

  useEffect(() => {
    if (location.hash === "#rca") document.getElementById("rca")?.scrollIntoView({ behavior: "smooth" });
  }, [location.hash]);

  return (
    <>
      <PageHeader
        eyebrow={
          <span className="flex flex-wrap items-center gap-2">
            {d.summary.source === "legacy" ? <Badge tone="neutral">CLI run</Badge> : null}
            {d.run.name} · <span className="font-mono">{d.run.run_id}</span>
          </span>
        }
        title={<span className="font-mono">{r.experiment_id}</span>}
        description={`${r.target_service} · ${r.fault_type} · executed ${fmtTime(r.started_at, true)}`}
      />

      {/* Health vs resilience: two distinct signals */}
      <div className="mb-4 grid gap-3 md:grid-cols-2">
        <SignalCard
          icon={<HeartPulse className="size-4" />}
          label="Health status"
          caption="Snapshot of the API /health endpoint while the fault was active (executor)."
          value={<HealthBadge value={r.status} />}
        />
        <SignalCard
          icon={<ShieldHalf className="size-4" />}
          label="Resilience"
          caption="Deterministic assessment from stacktester/resilience.py."
          value={
            <span className="flex items-center gap-3">
              <ClassificationBadge value={ra?.classification} showRaw />
              <span className="text-lg font-semibold tabular-nums text-ink">
                {fmtScore(ra?.overall_score)}
                <span className="ml-0.5 text-xs font-normal text-ink-3">/100</span>
              </span>
            </span>
          }
        />
      </div>

      {!r.cleanup_ok ? (
        <Callout tone="critical" title="Cleanup failed" className="mb-4">
          The injected fault may still be active. Check the Toxiproxy state on the Infrastructure page before running more experiments.
          {r.cleanup_errors?.length ? (
            <ul className="mt-1 list-disc pl-4">{r.cleanup_errors.map((e, i) => <li key={i}>{e}</li>)}</ul>
          ) : null}
        </Callout>
      ) : null}
      {r.preflight_warning ? (
        <Callout tone="warn" title="Pre-flight warning" className="mb-4">{r.preflight_warning}</Callout>
      ) : null}

      <div className="grid gap-4 xl:grid-cols-3">
        <Card>
          <CardHeader title="Configuration" description={d.configuration ? "From the executed plan" : undefined} />
          <CardBody>
            {d.configuration ? (
              <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-[13px]">
                <Row k="Target">{d.configuration.target_service}</Row>
                <Row k="Fault">{d.configuration.fault_type}</Row>
                <Row k="Duration">{d.configuration.duration_seconds} s</Row>
                {(["latency_ms", "jitter_ms", "rate_kb", "timeout_ms", "average_size", "size_variation", "delay_us"] as const)
                  .filter((k) => d.configuration![k] !== null)
                  .map((k) => <Row key={k} k={k}><span className="font-mono">{d.configuration![k]}</span></Row>)}
                <Row k="Risk">{d.configuration.risk_level}</Row>
                <Row k="Rationale">{d.configuration.rationale}</Row>
                <Row k="Expected">{d.configuration.expected_impact}</Row>
              </dl>
            ) : (
              <p className="text-[13px] text-ink-3">
                Not stored. CLI runs save only results in execution_report.json, not the plan configuration.
              </p>
            )}
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="Execution timeline" description="Recorded timestamps only" />
          <CardBody>
            <Timeline r={r} />
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="Fault injection & cleanup" />
          <CardBody className="space-y-2.5 text-[13px]">
            <StatusLine ok={r.inject_ok} label="Fault injected" />
            <StatusLine ok={r.cleanup_ok} label="Fault removed (cleanup)" sub={r.cleanup_completed_at ? fmtTime(r.cleanup_completed_at, true) : undefined} />
            {r.cleanup_method ? (
              <div className="flex justify-between">
                <span className="text-ink-3">Cleanup method</span>
                <span className="text-ink">
                  {humanize(r.cleanup_method)}
                  {r.cleanup_verified ? " · verified" : r.cleanup_verified === false ? " · not verified" : ""}
                </span>
              </div>
            ) : null}
            {r.cleanup_ok && r.cleanup_errors?.length ? (
              <p className="text-xs text-ink-3">Escalation was needed: {r.cleanup_errors.join("; ")}</p>
            ) : null}
            <div className="flex justify-between border-t border-line pt-2.5">
              <span className="text-ink-3">Recovery</span>
              <span className="text-ink">{m ? humanize(m.recovery_status) : "—"}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-ink-3">Recovery time</span>
              <span className="tabular-nums text-ink">{fmtSec(m?.recovery_time_seconds)}</span>
            </div>
            {m?.recovery_window_seconds != null ? (
              <div className="flex justify-between">
                <span className="text-ink-3">Recovery observed</span>
                <span className="tabular-nums text-ink">
                  {m.recovery_cycles_observed ?? 0} cycle(s) / {fmtSec(m.recovery_window_seconds)} window
                  {m.recovery_observation_ended ? ` · ${humanize(m.recovery_observation_ended)}` : ""}
                </span>
              </div>
            ) : null}
            {r.baseline_health ? (
              <div className="flex justify-between">
                <span className="text-ink-3">Pre-flight</span>
                <span className="text-ink">
                  {r.baseline_health.ready ? "Ready" : "Not ready"}
                  {r.baseline_health.cooldown_waited_seconds > 0
                    ? ` · cooldown ${fmtSec(r.baseline_health.cooldown_waited_seconds)}` : ""}
                </span>
              </div>
            ) : null}
            {r.probe_payload_bytes ? (
              <div className="flex justify-between">
                <span className="text-ink-3">Probe payload</span>
                <span className="tabular-nums text-ink">{r.probe_payload_bytes} bytes</span>
              </div>
            ) : null}
            <div className="flex justify-between">
              <span className="text-ink-3">Actual run time</span>
              <span className="tabular-nums text-ink">{fmtSec(r.actual_duration_seconds)}</span>
            </div>
            {r.probe_key ? (
              <div className="flex justify-between gap-2">
                <span className="text-ink-3">Probe key</span>
                <span className="truncate font-mono text-[11px] text-ink-2">{r.probe_key}</span>
              </div>
            ) : null}
            {r.error ? <p className="rounded border border-critical/30 bg-critical/5 px-2.5 py-2 text-xs text-ink-2">{r.error}</p> : null}
          </CardBody>
        </Card>
      </div>

      {m ? (
        <>
          <div className="mt-4 grid gap-3 md:grid-cols-3">
            {(["baseline", "during_fault", "recovery"] as const).map((s) => (
              <Card key={s} className="px-4 py-3">
                <div className="mb-2 text-xs font-medium text-ink-3">{humanize(s)}</div>
                <div className="grid grid-cols-3 gap-2">
                  <Kv k="Avg latency" v={fmtMs(m[s].average_latency_ms)} />
                  <Kv k="Success" v={fmtPct(m[s].success_rate)} />
                  <Kv k="Errors" v={fmtPct(m[s].error_rate)} />
                </div>
                <div className="mt-1.5 text-[11px] text-ink-3">
                  {m[s].total_requests} requests · {m[s].failed_requests} failed
                </div>
              </Card>
            ))}
          </div>

          <div className="mt-4 grid gap-4 xl:grid-cols-2">
            <Card>
              <CardHeader
                title="Latency comparison"
                description={`Average client latency per stage${m.latency_increase_percent != null ? ` · +${m.latency_increase_percent}% during fault` : ""}`}
              />
              <CardBody><LatencyChart metrics={m} /></CardBody>
            </Card>
            <Card>
              <CardHeader title="Stage metrics" description="Table view of the chart and rates" />
              <CardBody><MetricsTable metrics={m} /></CardBody>
            </Card>
          </div>
        </>
      ) : (
        <Card className="mt-4"><EmptyState title="No metrics recorded for this experiment" /></Card>
      )}

      <div className="mt-4 grid gap-4 xl:grid-cols-2">
        <Card>
          <CardHeader title="Resilience score breakdown" description="Dimension scores, weights and evidence notes as stored" />
          <CardBody>
            {ra ? <ResilienceBreakdown assessment={ra} /> : <EmptyState title="No resilience assessment" />}
          </CardBody>
        </Card>
        <Card>
          <CardHeader title="Health-check results" description="API /health response captured during the fault" />
          <CardBody><HealthChecks body={r.health_response} /></CardBody>
        </Card>
      </div>

      <RcaCard d={d} reload={reload} />
    </>
  );
}

function SignalCard({ icon, label, caption, value }: { icon: ReactNode; label: string; caption: string; value: ReactNode }) {
  return (
    <Card className="flex items-center justify-between gap-4 px-4 py-3.5">
      <div className="flex items-start gap-2.5">
        <div className="mt-0.5 text-ink-3">{icon}</div>
        <div>
          <div className="text-[13px] font-medium text-ink">{label}</div>
          <div className="text-xs text-ink-3">{caption}</div>
        </div>
      </div>
      <div className="shrink-0">{value}</div>
    </Card>
  );
}

function Row({ k, children }: { k: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-ink-3">{k}</dt>
      <dd className="min-w-0 break-words text-ink">{children}</dd>
    </>
  );
}

function Kv({ k, v }: { k: string; v: string }) {
  return (
    <div>
      <div className="text-[11px] text-ink-3">{k}</div>
      <div className="text-sm font-medium tabular-nums text-ink">{v}</div>
    </div>
  );
}

function StatusLine({ ok, label, sub }: { ok: boolean; label: string; sub?: string }) {
  return (
    <div className="flex items-center justify-between">
      <span className="flex items-center gap-2 text-ink">
        {ok ? <CheckCircle2 className="size-4 text-good" /> : <XCircle className="size-4 text-critical" />}
        {label}
      </span>
      <span className="text-xs text-ink-3">{sub ?? (ok ? "OK" : "Failed")}</span>
    </div>
  );
}

function firstTs(cycles: ProbeCycle[]): string | null {
  return cycles[0]?.observations?.[0]?.timestamp ?? null;
}
function lastTs(cycles: ProbeCycle[]): string | null {
  const c = cycles[cycles.length - 1];
  const o = c?.observations?.[c.observations.length - 1];
  return o?.timestamp ?? null;
}

function Timeline({ r }: { r: Detail["result"] }) {
  const o = r.observations;
  const events: [string, string | null, string?][] = [
    ["Experiment started", r.started_at],
    ["Baseline probes", firstTs(o.baseline), `${o.baseline.length} cycle(s)`],
    ["First during-fault probe", firstTs(o.during_fault), `${o.during_fault.length} cycle(s)`],
    ["Last during-fault probe", lastTs(o.during_fault)],
    ["Fault removed", r.cleanup_completed_at],
    ["Recovery probes", firstTs(o.recovery), `${o.recovery.length} cycle(s)`],
    ["Experiment finished", r.finished_at],
  ];
  const shown = events.filter(([, t]) => t);
  if (!shown.length) return <p className="text-[13px] text-ink-3">No timestamps recorded.</p>;
  return (
    <ol className="relative space-y-3 border-l border-line pl-4">
      {shown.map(([label, t, note]) => (
        <li key={label} className="relative">
          <span className="absolute -left-[21px] top-1.5 size-2 rounded-full border border-canvas bg-series" aria-hidden />
          <div className="text-[13px] text-ink">{label}</div>
          <div className="text-[11px] tabular-nums text-ink-3">
            {fmtTime(t, true)}
            {note ? ` · ${note}` : ""}
          </div>
        </li>
      ))}
    </ol>
  );
}

function HealthChecks({ body }: { body: Record<string, unknown> }) {
  const checks = (body?.checks ?? null) as Record<string, unknown> | null;
  if (!body || !Object.keys(body).length) return <p className="text-[13px] text-ink-3">No health response recorded.</p>;
  return (
    <div className="space-y-3 text-[13px]">
      <div className="flex justify-between">
        <span className="text-ink-3">Reported status</span>
        <span className="font-mono text-ink">{String(body.status ?? body.error ?? "—")}</span>
      </div>
      {checks ? (
        <table className="w-full">
          <tbody>
            {Object.entries(checks).map(([k, v]) => (
              <tr key={k} className="border-t border-line">
                <td className="py-1.5 pr-3 font-mono text-xs text-ink-2">{k}</td>
                <td className="py-1.5 text-right font-mono text-xs text-ink">
                  {typeof v === "object" && v !== null
                    ? Object.entries(v as Record<string, unknown>).map(([a, b]) => `${a}=${String(b)}`).join("  ")
                    : String(v)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <pre className="overflow-auto rounded border border-line bg-canvas p-2 font-mono text-[11px] text-ink-2">{JSON.stringify(body, null, 2)}</pre>
      )}
    </div>
  );
}

function RcaCard({ d, reload }: { d: Detail; reload: () => void }) {
  const toast = useToast();
  const [jobId, setJobId] = useState<string>();
  const [starting, setStarting] = useState(false);
  const { job } = useJob(jobId, (j) => {
    reload();
    if (j.status === "completed") toast({ tone: "success", title: "Analysis completed" });
    else toast({ tone: "error", title: "Analysis failed", description: j.error ?? undefined });
  });
  const rca = d.rca?.status === "completed" ? d.rca : null;
  // Re-attach to an analysis already running for this experiment.
  const runningJobId = d.analysis_job?.job_id;
  useEffect(() => {
    if (runningJobId && !jobId) setJobId(runningJobId);
  }, [runningJobId, jobId]);

  const start = async () => {
    if (starting) return;
    setStarting(true);
    try {
      const j = await api.analyzeExperiment(d.summary.id);
      setJobId(j.job_id);
    } catch (e) {
      toast({ tone: "error", title: "Could not start analysis", description: (e as Error).message });
      reload();
    } finally {
      setStarting(false);
    }
  };

  return (
    <Card className="mt-4 scroll-mt-20" id="rca">
      <CardHeader
        title="Root cause analysis"
        description={
          rca
            ? `Resilience Analysis Agent · ${fmtTime(rca.generated_at)} · ${rca.missing_sections.length ? `missing: ${rca.missing_sections.join(", ")}` : "all 11 sections present"}`
            : "Resilience Analysis Agent report"
        }
        actions={
          rca ? (
            <>
              <ValidationBadge status={rca.validation_status} />
              <Link to={`/reports?report=${encodeURIComponent(rca.report_id)}`}><Button size="sm" variant="ghost">Open in reports</Button></Link>
              <a href={api.reportDownloadUrl(rca.report_id)} download>
                <Button size="sm" variant="outline"><Download className="size-3.5" /> Download</Button>
              </a>
            </>
          ) : null
        }
      />
      <CardBody>
        <div className="mb-4">
          <AnalysisWorkflow detail={d} job={job ?? null} starting={starting} onStart={start} />
        </div>
        {rca ? (
          <>
            {rca.kind === "run" ? <RevalidateReport key={d.summary.id} recordId={d.summary.id} rca={rca} onRevalidated={reload} /> : null}
            <AnalyzerInfo rca={rca} /><Markdown>{rca.rca_markdown}</Markdown>
          </>
        ) : (
          <EmptyState title="No RCA report" description={d.can_analyze ? "Click Start Analysis to run the Resilience Analysis Agent on this experiment's saved evidence." : d.analyze_unavailable_reason ?? undefined} />
        )}
      </CardBody>
    </Card>
  );
}
