import {
  ArrowRight, Ban, Bot, CheckCircle2, Download, FileSearch, FileUp, FolderOpen, GitBranch, Play, Sparkles,
  Trash2, Workflow,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { AnalysisWorkflow } from "@/components/AnalysisWorkflow";
import { AnalyzerInfo, ValidationBadge } from "@/components/AnalyzerInfo";
import { JobMonitor } from "@/components/JobMonitor";
import { Markdown } from "@/components/Markdown";
import { MetricsTable } from "@/components/MetricsTable";
import { MultiAnalysis } from "@/components/MultiAnalysis";
import { RevalidateReport } from "@/components/RevalidateReport";
import { PageHeader } from "@/components/PageHeader";
import { ResilienceBreakdown } from "@/components/ResilienceBreakdown";
import { ClassificationBadge, HealthBadge, PlanStatusBadge } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/dialog";
import { Callout, EmptyState, ErrorState, Skeleton } from "@/components/ui/feedback";
import { Field, Select, Textarea } from "@/components/ui/form";
import { useToast } from "@/components/ui/toast";
import { api, ApiError } from "@/lib/api";
import { fmtRelative, fmtSec, fmtTime, humanize } from "@/lib/format";
import { analysisStatusInfo } from "@/lib/analysisState";
import { useApi } from "@/lib/hooks";
import { extractSection } from "@/lib/markdown";
import { MAX_SELECTION, pruneSelection, selectionBlocker } from "@/lib/multiAnalysis";
import { planActions, shortError } from "@/lib/planStatus";
import type { ResilienceTest, Job, PlanListItem, PlanRecord } from "@/lib/types";
import { useJob } from "@/lib/useJob";
import { cn } from "@/lib/utils";

export default function Agents() {
  const [params, setParams] = useSearchParams();
  const tab = params.get("tab") === "analyzer" ? "analyzer" : "planner";
  const setTab = (t: string) => {
    const next = new URLSearchParams(params);
    next.set("tab", t);
    setParams(next, { replace: true });
  };
  return (
    <>
      <PageHeader
        title="AI Agents"
        description="Agent 1 plans, the deterministic Resilience Test Executor tests, and Agent 2 analyses only when you click Start Analysis."
      />
      <div className="mb-5 grid gap-3 md:grid-cols-2" role="tablist">
        <AgentTab
          active={tab === "planner"}
          onClick={() => setTab("planner")}
          icon={<Workflow className="size-4" />}
          title="Resilience Planning Agent"
          text="Analyzes Docker Compose infrastructure and generates resilience test plans."
        />
        <AgentTab
          active={tab === "analyzer"}
          onClick={() => setTab("analyzer")}
          icon={<FileSearch className="size-4" />}
          title="Resilience Analysis Agent"
          text="On your request, analyses a completed experiment's saved evidence and writes the root cause analysis report."
        />
      </div>
      {tab === "planner" ? <PlannerPanel /> : <AnalyzerPanel />}
    </>
  );
}

function AgentTab({ active, onClick, icon, title, text }: {
  active: boolean; onClick: () => void; icon: React.ReactNode; title: string; text: string;
}) {
  return (
    <button
      role="tab"
      aria-selected={active}
      onClick={onClick}
      className={cn(
        "flex items-start gap-3 rounded-lg border p-4 text-left transition-colors",
        active ? "border-accent/50 bg-panel-2" : "border-line bg-panel hover:border-line-strong",
      )}
    >
      <div className={cn("rounded-md border p-2", active ? "border-accent/40 bg-accent-soft text-accent" : "border-line text-ink-3")}>
        {icon}
      </div>
      <div>
        <div className="text-sm font-semibold text-ink">{title}</div>
        <div className="mt-0.5 text-[13px] text-ink-3">{text}</div>
      </div>
    </button>
  );
}

// ── Planner ─────────────────────────────────────────────────

function PlannerPanel() {
  const toast = useToast();
  const [params, setParams] = useSearchParams();
  const planId = params.get("plan");
  const [yaml, setYaml] = useState("");
  const [filename, setFilename] = useState<string>();
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<Error>();
  const [plannerJobId, setPlannerJobId] = useState<string>();
  const [execJobId, setExecJobId] = useState<string>();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [busy, setBusy] = useState<"approve" | "execute" | null>(null);
  // Plan-history operations: one cancel/delete in flight per plan.
  const [rowBusy, setRowBusy] = useState<Record<string, "cancel" | "delete">>({});
  const [pendingDelete, setPendingDelete] = useState<PlanListItem | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const plan = useApi(() => api.plan(planId!), [planId], { enabled: !!planId });
  const plans = useApi(api.plans, [planId]);
  const p = planId ? plan.data : undefined;

  // Reopening a stored plan restores its Compose input.
  useEffect(() => {
    if (p?.compose_yaml) {
      setYaml(p.compose_yaml);
      setFilename(p.filename);
    }
  }, [p?.plan_id]); // eslint-disable-line react-hooks/exhaustive-deps

  const plannerJob = useJob(plannerJobId, (j) => {
    plan.reload();
    plans.reload();
    if (j.status === "completed") toast({ tone: "success", title: "Plan generated", description: "Review the experiments, then approve the plan." });
    else if (j.status === "cancelled") toast({ tone: "info", title: "Plan generation cancelled" });
    else toast({ tone: "error", title: "Planner failed", description: j.error ?? undefined });
  });
  const execJob = useJob(execJobId, (j) => {
    if (j.status === "completed") toast({ tone: "success", title: "Plan execution finished", description: "Results and evidence are saved. Open the Resilience Analysis Agent and click Start Analysis to generate the RCA." });
    else toast({ tone: "error", title: "Execution failed", description: j.error ?? undefined });
  });

  const selectPlan = (id: string | null) => {
    const next = new URLSearchParams(params);
    if (id) next.set("plan", id); else next.delete("plan");
    setParams(next, { replace: true });
  };

  const loadProjectCompose = async () => {
    try {
      const r = await api.projectCompose();
      setYaml(r.compose_yaml);
      setFilename(r.filename);
    } catch (e) {
      toast({ tone: "error", title: "Could not load docker-compose.yml", description: (e as Error).message });
    }
  };

  const onFile = async (f: File | undefined) => {
    if (!f) return;
    if (f.size > 256 * 1024) {
      toast({ tone: "error", title: "File too large", description: "Compose files are limited to 256 KB." });
      return;
    }
    setYaml(await f.text());
    setFilename(f.name);
  };

  const analyze = async () => {
    setSubmitting(true);
    setSubmitError(undefined);
    try {
      const r = await api.analyzeCompose(yaml, filename);
      setPlannerJobId(r.job.job_id);
      setExecJobId(undefined);
      selectPlan(r.plan.plan_id);
      toast({ tone: "info", title: "Infrastructure parsed", description: "Resilience Planning Agent is generating hypotheses…" });
    } catch (e) {
      setSubmitError(e as Error);
    } finally {
      setSubmitting(false);
    }
  };

  const approve = async () => {
    if (!p) return;
    setBusy("approve");
    try {
      await api.approvePlan(p.plan_id);
      plan.reload();
      plans.reload();
      toast({ tone: "success", title: "Plan approved" });
    } catch (e) {
      toast({ tone: "error", title: "Approval rejected", description: (e as Error).message });
    } finally {
      setBusy(null);
    }
  };

  const execute = async () => {
    if (!p) return;
    setBusy("execute");
    try {
      const job = await api.executePlan(p.plan_id);
      setExecJobId(job.job_id);
      setConfirmOpen(false);
      plan.reload();
      toast({ tone: "info", title: "Execution started", description: job.job_id });
    } catch (e) {
      toast({ tone: "error", title: "Could not start execution", description: (e as Error).message });
    } finally {
      setBusy(null);
    }
  };

  const setRow = (id: string, op: "cancel" | "delete" | null) =>
    setRowBusy((r) => {
      const next = { ...r };
      if (op) next[id] = op; else delete next[id];
      return next;
    });

  const cancelGeneration = async (id: string) => {
    setRow(id, "cancel");
    try {
      await api.cancelPlan(id);
      toast({ tone: "info", title: "Plan generation cancelled", description: id });
    } catch (e) {
      // 409: the plan already completed or failed; the refresh below shows its real state.
      toast({ tone: "error", title: "Could not cancel generation", description: (e as Error).message });
    } finally {
      setRow(id, null);
      plans.reload();
      if (id === planId) plan.reload();
    }
  };

  const deletePlan = async (item: PlanListItem) => {
    const id = item.plan_id;
    setRow(id, "delete");
    try {
      await api.deletePlan(id);
      toast({ tone: "success", title: "Plan deleted", description: id });
    } catch (e) {
      if (e instanceof ApiError && e.status === 404) {
        toast({ tone: "info", title: "Plan was already deleted", description: id });
      } else {
        toast({ tone: "error", title: "Could not delete plan", description: (e as Error).message });
        return;
      }
    } finally {
      setRow(id, null);
      setPendingDelete(null);
      plans.reload();
    }
    if (id === planId) {
      setPlannerJobId(undefined);
      setExecJobId(undefined);
      selectPlan(null);
    }
  };

  const execRunning = execJob.job?.status === "running" || execJob.job?.status === "queued";
  const cp = p?.test_plan;
  const generating = p?.status === "generating" || plannerJob.job?.status === "running";

  return (
    <div className="space-y-4">
      <div className="grid gap-4 xl:grid-cols-3">
        <Card className="xl:col-span-2">
          <CardHeader
            title="Docker Compose input"
            description="Upload or paste a Compose file. It is parsed server-side as YAML only; nothing in it is executed."
            icon={<FileUp className="size-4" />}
          />
          <CardBody className="space-y-3">
            <div className="flex flex-wrap gap-2">
              <input
                ref={fileRef}
                type="file"
                accept=".yml,.yaml,text/yaml,application/x-yaml"
                className="hidden"
                onChange={(e) => {
                  onFile(e.target.files?.[0]);
                  e.target.value = "";
                }}
              />
              <Button size="sm" variant="outline" onClick={() => fileRef.current?.click()}>
                <FileUp className="size-3.5" /> Upload file
              </Button>
              <Button size="sm" variant="outline" onClick={loadProjectCompose}>
                <FolderOpen className="size-3.5" /> Load project docker-compose.yml
              </Button>
              {filename ? <span className="self-center text-xs text-ink-3">{filename}</span> : null}
            </div>
            <Textarea
              rows={12}
              value={yaml}
              onChange={(e) => {
                setYaml(e.target.value);
                setFilename(undefined);
              }}
              placeholder={"services:\n  api:\n    build: ./api\n    depends_on: [toxiproxy-redis]\n  ..."}
              spellCheck={false}
              aria-label="Docker Compose YAML"
            />
            {submitError ? <ErrorState error={submitError} /> : null}
            <div className="flex items-center justify-between gap-3">
              <span className="text-xs text-ink-3">Max 256 KB · LLM: gpt-4o-mini (requires OPENAI_API_KEY)</span>
              <Button variant="primary" onClick={analyze} loading={submitting} disabled={!yaml.trim()}>
                <Sparkles className="size-3.5" /> Analyze infrastructure
              </Button>
            </div>
          </CardBody>
        </Card>

        <Card>
          <CardHeader title="Plan history" description="Stored in data/plans/" />
          <div className="max-h-[420px] overflow-y-auto">
            {plans.error ? (
              <ErrorState error={plans.error} className="m-3" />
            ) : !plans.data ? (
              <div className="space-y-2 p-4"><Skeleton className="h-10" /><Skeleton className="h-10" /></div>
            ) : plans.data.length ? (
              <ul>
                {plans.data.map((x) => {
                  const op = rowBusy[x.plan_id];
                  const acts = planActions(x.status, {
                    busy: !!op,
                    executing: x.plan_id === planId && execRunning,
                  });
                  const err = x.status === "failed" ? shortError(x.error) : null;
                  return (
                    <li
                      key={x.plan_id}
                      className={cn(
                        "flex items-center gap-1 border-b border-line pr-2 last:border-0 hover:bg-panel-2",
                        x.plan_id === planId && "bg-panel-2",
                      )}
                    >
                      <button
                        onClick={() => { setPlannerJobId(undefined); setExecJobId(undefined); selectPlan(x.plan_id); }}
                        className="flex min-w-0 flex-1 items-center justify-between gap-2 py-2.5 pl-4 text-left"
                      >
                        <div className="min-w-0">
                          <div className="truncate font-mono text-xs text-ink">{x.plan_id}</div>
                          <div className="text-[11px] text-ink-3">
                            {x.filename} · {x.total_experiments} exp · {fmtRelative(x.created_at)}
                          </div>
                          {err ? (
                            <div className="truncate text-[11px] text-critical" title={x.error ?? undefined}>{err}</div>
                          ) : null}
                        </div>
                        <PlanStatusBadge value={x.status} />
                      </button>
                      {x.status === "generating" ? (
                        <Button
                          variant="ghost"
                          size="icon"
                          onClick={() => cancelGeneration(x.plan_id)}
                          loading={op === "cancel"}
                          disabled={!acts.cancel}
                          title="Cancel plan generation"
                          aria-label={`Cancel generation of ${x.plan_id}`}
                        >
                          {op === "cancel" ? null : <Ban className="size-3.5" />}
                        </Button>
                      ) : null}
                      <Button
                        variant="ghost"
                        size="icon"
                        className="hover:text-critical"
                        onClick={() => setPendingDelete(x)}
                        disabled={!acts.delete}
                        title={acts.deleteHint}
                        aria-label={`Delete plan ${x.plan_id}`}
                      >
                        <Trash2 className="size-3.5" />
                      </Button>
                    </li>
                  );
                })}
              </ul>
            ) : (
              <EmptyState title="No plans yet" description="Analyze a Compose file to create one." />
            )}
          </div>
        </Card>
      </div>

      {planId && plan.error ? <ErrorState error={plan.error} onRetry={plan.reload} /> : null}

      {plannerJob.job && plannerJob.job.status !== "completed" ? (
        <Card>
          <CardHeader title="Resilience Planning Agent run" description={plannerJob.job.job_id} />
          <CardBody><JobMonitor job={plannerJob.job} showLogs /></CardBody>
        </Card>
      ) : null}

      {p ? (
        <>
          <div className="grid gap-4 xl:grid-cols-2">
            <Card>
              <CardHeader
                title={`Detected services (${Object.keys(p.services).length})`}
                description={`From ${p.filename} — parsed by the planner's compose parser`}
                icon={<Bot className="size-4" />}
              />
              <div className="overflow-x-auto">
                <table className="w-full text-[13px]">
                  <thead>
                    <tr className="border-b border-line text-left text-xs text-ink-3">
                      <th className="px-4 py-2 font-medium">Service</th>
                      <th className="px-3 py-2 font-medium">Role</th>
                      <th className="px-3 py-2 font-medium">Image / build</th>
                      <th className="px-4 py-2 font-medium">Ports</th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.values(p.services).map((s) => (
                      <tr key={s.name} className="border-b border-line last:border-0">
                        <td className="px-4 py-2 font-mono text-xs text-ink">
                          {s.name}
                        </td>
                        <td className="px-3 py-2 text-ink-2">{s.role}</td>
                        <td className="max-w-[200px] truncate px-3 py-2 text-xs text-ink-2">{s.image ?? `build: ${s.build}`}</td>
                        <td className="px-4 py-2 text-xs text-ink-3">{s.ports.join(", ") || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
            <Card>
              <CardHeader title="Dependencies" description="Directed edges from depends_on (service → dependency)" icon={<GitBranch className="size-4" />} />
              <CardBody>
                <DependencyList plan={p} />
              </CardBody>
            </Card>
          </div>

          <Card>
            <CardHeader
              title="Generated experiment hypotheses"
              description={cp ? cp.summary : p.status === "failed" ? "Plan generation failed"
                : p.status === "cancelled" ? "Plan generation was cancelled" : "Waiting for the Resilience Planning Agent"}
              actions={
                <>
                  <PlanStatusBadge value={p.status} />
                  {p.status === "generating" ? (
                    <Button
                      size="sm"
                      variant="outline"
                      onClick={() => cancelGeneration(p.plan_id)}
                      loading={rowBusy[p.plan_id] === "cancel"}
                      disabled={!!rowBusy[p.plan_id]}
                      title="Stop the Resilience Planning Agent and discard this generation"
                    >
                      <Ban className="size-3.5" /> Cancel generation
                    </Button>
                  ) : null}
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={approve}
                    loading={busy === "approve"}
                    disabled={!cp || p.status !== "draft"}
                    title={p.status === "draft" ? "Validate and approve this plan" : "Only a generated draft can be approved"}
                  >
                    <CheckCircle2 className="size-3.5" /> {p.status === "draft" ? "Approve plan" : p.approved_at ? "Approved" : "Approve plan"}
                  </Button>
                  <Button
                    size="sm"
                    variant="primary"
                    onClick={() => setConfirmOpen(true)}
                    disabled={!cp || !["approved", "executed"].includes(p.status) || execJob.job?.status === "running"}
                    title={["approved", "executed"].includes(p.status) ? "Run with the Resilience Test Executor" : "Approve the plan first"}
                  >
                    <Play className="size-3.5" /> Execute plan
                  </Button>
                </>
              }
            />
            <CardBody>
              {p.status === "failed" ? (
                <ErrorState error={new Error(p.error ?? "Planner failed")} />
              ) : p.status === "cancelled" ? (
                <Callout tone="neutral" title="Generation cancelled">
                  The Resilience Planning Agent run for this plan was stopped{p.cancelled_at ? ` ${fmtRelative(p.cancelled_at)}` : ""}. Analyze the
                  Compose file again to generate a new plan, or delete this one from Plan history.
                </Callout>
              ) : generating || !cp ? (
                <div className="space-y-2"><Skeleton className="h-16" /><Skeleton className="h-16" /></div>
              ) : (
                <div className="space-y-4">
                  {cp.warnings.length ? (
                    <Callout tone="warn" title="Planner warnings">
                      <ul className="mt-1 list-disc pl-4">{cp.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>
                    </Callout>
                  ) : null}
                  {(() => {
                    // Shown only for checks not already recorded in the plan's own warnings.
                    const extra = (p.review_warnings ?? []).filter((w) => !cp.warnings.includes(w));
                    return extra.length ? (
                      <Callout tone="warn" title="Fault-semantics review">
                        <ul className="mt-1 list-disc pl-4">{extra.map((w, i) => <li key={i}>{w}</li>)}</ul>
                      </Callout>
                    ) : null;
                  })()}
                  <ol className="space-y-2">
                    {cp.execution_order.map((id, i) => {
                      const e = cp.experiments.find((x) => x.experiment_id === id);
                      return e ? <Hypothesis key={id} index={i + 1} e={e} /> : null;
                    })}
                  </ol>
                  <details className="rounded-md border border-line bg-panel-2">
                    <summary className="cursor-pointer px-3 py-2 text-xs text-ink-2">Experiment configuration preview (ResilienceTestPlan JSON)</summary>
                    <pre className="max-h-96 overflow-auto border-t border-line p-3 font-mono text-[11.5px] text-ink-2">
                      {JSON.stringify(cp, null, 2)}
                    </pre>
                  </details>
                </div>
              )}
            </CardBody>
          </Card>

          {execJob.job ? (
            <Card>
              <CardHeader
                title="Plan execution"
                description={execJob.job.job_id}
                actions={execJob.job.status === "completed" ? <Link to="/experiments" className="text-xs text-accent hover:underline">View results</Link> : null}
              />
              <CardBody><JobMonitor job={execJob.job} /></CardBody>
            </Card>
          ) : null}

          <ConfirmDialog
            open={confirmOpen}
            onOpenChange={setConfirmOpen}
            title="Execute resilience test plan?"
            description="Faults will be injected into the local stack through Toxiproxy. Each fault is removed after its duration."
            confirmLabel="Inject faults"
            tone="danger"
            busy={busy === "execute"}
            onConfirm={execute}
          >
            {cp ? (
              <ul className="space-y-1.5 text-[13px]">
                {cp.experiments.map((e) => (
                  <li key={e.experiment_id} className="flex justify-between gap-3">
                    <span className="truncate font-mono text-xs text-ink">{e.experiment_id}</span>
                    <span className="shrink-0 text-ink-3">{e.target_service} · {e.fault_type} · {e.duration_seconds}s</span>
                  </li>
                ))}
                <li className="border-t border-line pt-2 text-xs text-ink-3">
                  Estimated fault time: {cp.experiments.reduce((a, e) => a + e.duration_seconds, 0)} s plus probing and RCA generation.
                </li>
              </ul>
            ) : null}
          </ConfirmDialog>
        </>
      ) : !planId ? (
        <Card>
          <EmptyState
            icon={<Workflow className="size-5" />}
            title="No plan selected"
            description="Analyze a Compose file or choose a previous plan to see detected services, dependencies and generated hypotheses."
          />
        </Card>
      ) : null}

      <ConfirmDialog
        open={!!pendingDelete}
        onOpenChange={(o) => { if (!o && !(pendingDelete && rowBusy[pendingDelete.plan_id])) setPendingDelete(null); }}
        title="Delete plan?"
        description={pendingDelete ? (
          <>
            <span className="font-mono text-ink">{pendingDelete.plan_id}</span>
            {" "}({pendingDelete.filename}) will be removed from Plan history. This cannot be undone.
          </>
        ) : undefined}
        confirmLabel="Delete plan"
        tone="danger"
        busy={!!pendingDelete && rowBusy[pendingDelete.plan_id] === "delete"}
        onConfirm={() => { if (pendingDelete) deletePlan(pendingDelete); }}
      >
        <p className="text-[13px] text-ink-2">
          Only this plan&apos;s file is deleted. Experiment runs, execution logs, metrics and RCA reports created
          from it are kept and stay available under Experiments and Reports.
        </p>
      </ConfirmDialog>
    </div>
  );
}

function DependencyList({ plan }: { plan: PlanRecord }) {
  const adj = plan.dependency_graph.adjacency;
  const rev = plan.dependency_graph.reverse_adjacency;
  const names = Object.keys(plan.services);
  if (!plan.dependency_graph.edges.length) {
    return <p className="text-[13px] text-ink-3">No depends_on relationships were declared.</p>;
  }
  return (
    <ul className="space-y-2">
      {names.map((n) => (
        <li key={n} className="flex flex-wrap items-center gap-1.5 text-[13px]">
          <span className="min-w-[130px] font-mono text-xs text-ink">{n}</span>
          {adj[n]?.length ? (
            <>
              <ArrowRight className="size-3 text-ink-3" aria-label="depends on" />
              {adj[n].map((d) => <Badge key={d} tone="neutral" className="font-mono">{d}</Badge>)}
            </>
          ) : (
            <span className="text-xs text-ink-3">no dependencies</span>
          )}
          {rev[n]?.length ? <span className="ml-auto text-[11px] text-ink-3">{rev[n].length} dependent(s)</span> : null}
        </li>
      ))}
    </ul>
  );
}

function Hypothesis({ index, e }: { index: number; e: ResilienceTest }) {
  const params = ([
    ["latency_ms", e.latency_ms], ["jitter_ms", e.jitter_ms], ["rate_kb", e.rate_kb],
    ["timeout_ms", e.timeout_ms], ["average_size", e.average_size],
    ["size_variation", e.size_variation], ["delay_us", e.delay_us],
  ] as const).filter(([, v]) => v !== null && v !== undefined);
  const risk = { low: "good", medium: "warn", high: "critical" } as const;
  return (
    <li className="rounded-md border border-line bg-panel-2 p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs tabular-nums text-ink-3">{index}.</span>
        <span className="font-mono text-[12.5px] text-ink">{e.experiment_id}</span>
        <Badge tone="accent">{e.fault_type}</Badge>
        <Badge tone="neutral">{e.target_service}</Badge>
        <Badge tone="neutral">{e.duration_seconds}s</Badge>
        <Badge tone={risk[e.risk_level]}>risk: {e.risk_level}</Badge>
        {params.length ? (
          <span className="font-mono text-[11px] text-ink-3">{params.map(([k, v]) => `${k}=${v}`).join(" ")}</span>
        ) : null}
      </div>
      <div className="mt-2 grid gap-2 text-[13px] md:grid-cols-3">
        <div><div className="text-[11px] text-ink-3">Hypothesis / rationale</div><p className="text-ink-2">{e.rationale}</p></div>
        <div><div className="text-[11px] text-ink-3">Expected impact</div><p className="text-ink-2">{e.expected_impact}</p></div>
        <div><div className="text-[11px] text-ink-3">Rollback</div><p className="text-ink-2">{e.rollback}</p></div>
      </div>
    </li>
  );
}

// ── Analyzer ────────────────────────────────────────────────

const MULTI_SELECTION_KEY = "stacktester.analysis.multiSelection";

function AnalyzerPanel() {
  const toast = useToast();
  const [params, setParams] = useSearchParams();
  const experiments = useApi(api.experiments, []);
  const multi = params.get("mode") === "multi";
  const selected = params.get("experiment") ?? experiments.data?.[0]?.id ?? null;
  const detail = useApi(() => api.experiment(selected!), [selected], { enabled: !!selected && !multi });
  // Multi-selection, kept across mode switches and page refreshes (this browser tab).
  const [multiSelected, setMultiSelectedState] = useState<string[]>(() => {
    try {
      return JSON.parse(sessionStorage.getItem(MULTI_SELECTION_KEY) ?? "[]") as string[];
    } catch {
      return [];
    }
  });
  const setMultiSelected = (ids: string[]) => {
    setMultiSelectedState(ids);
    sessionStorage.setItem(MULTI_SELECTION_KEY, JSON.stringify(ids));
  };
  // Drop ids that are no longer selectable (deleted, or now running elsewhere).
  useEffect(() => {
    if (!experiments.data) return;
    const ok = new Set(experiments.data.filter((e) => !selectionBlocker(e)).map((e) => e.id));
    const pruned = pruneSelection(multiSelected, ok);
    if (pruned.length !== multiSelected.length) setMultiSelected(pruned);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [experiments.data]);

  const setMode = (toMulti: boolean, experimentId?: string) => {
    const next = new URLSearchParams(params);
    if (toMulti) {
      next.set("mode", "multi");
      const current = experiments.data?.find((e) => e.id === selected);
      if (!multiSelected.length && current && !selectionBlocker(current)) setMultiSelected([current.id]);
    } else {
      next.delete("mode");
      const keep = experimentId ?? multiSelected[0];
      if (keep) next.set("experiment", keep);
    }
    setParams(next, { replace: true });
  };
  const [jobId, setJobId] = useState<string>();
  const [starting, setStarting] = useState(false);
  const { job } = useJob(jobId, (j: Job) => {
    detail.reload();
    experiments.reload();
    if (j.status === "completed") toast({ tone: "success", title: "Analysis completed" });
    else toast({ tone: "error", title: "Analysis failed", description: j.error ?? undefined });
  });

  useEffect(() => setJobId(undefined), [selected]);
  // Re-attach to an analysis that is already running (page reload, navigation, another tab).
  const runningJobId = detail.data?.analysis_job?.job_id;
  useEffect(() => {
    if (runningJobId && !jobId) setJobId(runningJobId);
  }, [runningJobId, jobId]);

  const select = (id: string) => {
    const next = new URLSearchParams(params);
    next.set("experiment", id);
    setParams(next, { replace: true });
  };

  const start = async () => {
    if (!selected) return;
    if (starting) return;                 // a second click while the request is in flight
    setStarting(true);
    try {
      const j = await api.analyzeExperiment(selected);
      setJobId(j.job_id);
      experiments.reload();
    } catch (e) {
      toast({ tone: "error", title: "Could not start analysis", description: (e as Error).message });
      detail.reload();
    } finally {
      setStarting(false);
    }
  };

  const d = detail.data;
  // The job for this experiment only (ignore a stale job from a previous selection).
  const activeJob = job && job.ref?.record_id === selected ? job : null;
  const rca = d?.rca?.status === "completed" ? d.rca : null;
  const recommendations = rca ? extractSection(rca.rca_markdown, "9. Recommendations") : null;

  const modeToggle = (
    <label className="flex w-fit cursor-pointer items-center gap-2 text-[13px] text-ink-2">
      <input
        type="checkbox"
        className="size-4"
        checked={multi}
        onChange={(e) => setMode(e.target.checked)}
      />
      Do you want to select more than one experiment?
      <span className="text-ink-3">(up to {MAX_SELECTION}, analysed one after another, plus a consolidated report)</span>
    </label>
  );

  if (multi) {
    return (
      <div className="space-y-4">
        <Card><CardBody>{modeToggle}</CardBody></Card>
        <MultiAnalysis
          experiments={experiments.data}
          selected={multiSelected}
          onSelectedChange={setMultiSelected}
          onViewRca={(id) => setMode(false, id)}
          onExperimentsChanged={experiments.reload}
        />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardBody className="space-y-3">
        <div className="flex flex-col gap-3 md:flex-row md:items-end">
          <div className="flex-1">
            <Field label="Select Experiment" htmlFor="exp-select">
              {experiments.error ? (
                <ErrorState error={experiments.error} onRetry={experiments.reload} />
              ) : (
                <Select
                  id="exp-select"
                  value={selected ?? ""}
                  onChange={(e) => select(e.target.value)}
                  disabled={!experiments.data?.length}
                >
                  {!experiments.data?.length ? <option value="">No experiments available</option> : null}
                  {experiments.data?.map((x) => (
                    <option key={x.id} value={x.id}>
                      {x.experiment_id} — {x.target_service}/{x.fault_type} — {fmtTime(x.started_at)}
                      {" — "}{analysisStatusInfo(x.analysis_status).label}
                      {x.rca_status === "completed" && x.rca_validation_status === "failed" ? " (validation failed)" : ""}
                    </option>
                  ))}
                </Select>
              )}
            </Field>
          </div>
          <div className="flex gap-2">
            {rca ? (
              <a href={api.reportDownloadUrl(rca.report_id)} download>
                <Button variant="outline"><Download className="size-3.5" /> Download report</Button>
              </a>
            ) : null}
            {d ? (
              <Link to={`/experiments/${encodeURIComponent(d.summary.id)}`}>
                <Button variant="ghost">Experiment details</Button>
              </Link>
            ) : null}
          </div>
        </div>
        {modeToggle}
        </CardBody>
      </Card>

      {!experiments.data?.length && !experiments.loading ? (
        <Card><EmptyState title="No completed experiments" description="The Analyzer works on experiments executed by the Resilience Test Executor." action={<Link to="/new"><Button size="sm">New experiment</Button></Link>} /></Card>
      ) : null}
      {detail.error ? <ErrorState error={detail.error} onRetry={detail.reload} /> : null}
      {d ? (
        <Card>
          <CardHeader
            title="Resilience Analysis Agent"
            description="Starts only when you click Start Analysis. Uses the evidence saved by the Resilience Test Executor."
            icon={<Sparkles className="size-4" />}
          />
          <CardBody>
            <AnalysisWorkflow detail={d} job={activeJob} starting={starting} onStart={start} />
            {activeJob?.logs?.length ? (
              <details className="mt-4 rounded-md border border-line bg-panel-2 px-3 py-2 text-[13px]">
                <summary className="cursor-pointer text-ink-2">Agent log ({activeJob.logs.length} lines)</summary>
                <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-ink-3">{activeJob.logs.join("\n")}</pre>
              </details>
            ) : null}
          </CardBody>
        </Card>
      ) : null}

      {selected && !d && detail.loading ? <Skeleton className="h-64" /> : null}

      {d ? (
        <>
          <div className="grid gap-4 xl:grid-cols-2">
            <Card>
              <CardHeader
                title="Performance metrics"
                description="Measured by the executor's probes (stacktester/metrics.py)"
                actions={<HealthBadge value={d.result.status} />}
              />
              <CardBody>
                {d.result.metrics ? (
                  <>
                    <MetricsTable metrics={d.result.metrics} />
                    <div className="mt-3 grid grid-cols-3 gap-2 text-xs">
                      <Mini label="Latency increase" value={d.result.metrics.latency_increase_percent != null ? `${d.result.metrics.latency_increase_percent}%` : "—"} />
                      <Mini label="Recovery" value={humanize(d.result.metrics.recovery_status)} />
                      <Mini label="Recovery time" value={fmtSec(d.result.metrics.recovery_time_seconds)} />
                    </div>
                  </>
                ) : (
                  <EmptyState title="No metrics recorded" />
                )}
              </CardBody>
            </Card>
            <Card>
              <CardHeader
                title="Resilience assessment"
                description="Deterministic score from stacktester/resilience.py — the Analyzer explains it but never recalculates it"
                actions={<ClassificationBadge value={d.summary.classification} />}
              />
              <CardBody>
                {d.result.resilience_assessment ? (
                  <ResilienceBreakdown assessment={d.result.resilience_assessment} />
                ) : (
                  <EmptyState title="No resilience assessment" description="This result pre-dates the resilience engine." />
                )}
              </CardBody>
            </Card>
          </div>

          {recommendations ? (
            <Card>
              <CardHeader title="Recommendations" description="Section 9 of the RCA report" />
              <CardBody><Markdown>{recommendations}</Markdown></CardBody>
            </Card>
          ) : null}

          <Card>
            <CardHeader
              title="RCA report"
              description={rca ? `Generated ${fmtTime(rca.generated_at)}${rca.missing_sections.length ? ` · missing sections: ${rca.missing_sections.join(", ")}` : " · all 11 sections present"}` : analysisStatusInfo(d.analysis_status).label}
              actions={rca ? <ValidationBadge status={rca.validation_status} /> : null}
            />
            <CardBody>
              {rca ? (
                <>
                  {rca.kind === "run" ? (
                    <RevalidateReport key={d.summary.id} recordId={d.summary.id} rca={rca}
                                      onRevalidated={() => { detail.reload(); experiments.reload(); }} />
                  ) : null}
                  <AnalyzerInfo rca={rca} /><Markdown>{rca.rca_markdown}</Markdown>
                </>
              ) : (
                <EmptyState title="No RCA report for this experiment" description={d.can_analyze ? "Click Start Analysis above to run the Resilience Analysis Agent on this experiment's saved evidence." : d.analyze_unavailable_reason ?? undefined} />
              )}
            </CardBody>
          </Card>
        </>
      ) : null}
    </div>
  );
}

function Mini({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded border border-line bg-panel-2 px-2.5 py-2">
      <div className="text-ink-3">{label}</div>
      <div className="mt-0.5 tabular-nums text-ink">{value}</div>
    </div>
  );
}
