import { Bot, FileText, FlaskConical, Gauge, PlayCircle, ShieldAlert, ShieldCheck } from "lucide-react";
import { Link } from "react-router";
import { PageHeader } from "@/components/PageHeader";
import { StatTile } from "@/components/StatTile";
import { ExperimentsTable } from "@/components/ExperimentsTable";
import { JobMonitor } from "@/components/JobMonitor";
import { ScoreTrendChart } from "@/components/charts/ScoreTrendChart";
import { AppStatusBadge, ClassificationBadge, ContainerBadge, JobStatusBadge } from "@/components/status";
import { Button } from "@/components/ui/button";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { EmptyState, ErrorState, Skeleton } from "@/components/ui/feedback";
import { api } from "@/lib/api";
import { fmtRelative, fmtScore, humanize } from "@/lib/format";
import { useApi } from "@/lib/hooks";
import { useHealth } from "@/lib/health";
import type { ActivityEntry } from "@/lib/types";

export default function Overview() {
  const summary = useApi(api.summary, [], { intervalMs: 20_000 });
  const s = summary.data;

  return (
    <>
      <PageHeader
        title="Overview"
        description="Resilience results from executed experiments, live infrastructure health, and recent agent activity."
        actions={
          <Link to="/new">
            <Button variant="primary" size="sm">
              <PlayCircle className="size-3.5" /> New experiment
            </Button>
          </Link>
        }
      />

      {summary.error ? <ErrorState error={summary.error} onRetry={summary.reload} className="mb-4" /> : null}

      {s?.active_execution ? <ActiveRun jobId={s.active_execution.job_id} /> : null}

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatTile
          label="Overall resilience score"
          icon={<Gauge className="size-4" />}
          loading={!s && summary.loading}
          value={fmtScore(s?.average_score)}
          unit={s?.average_score != null ? "/ 100" : undefined}
          sub={s ? (s.scored_experiments ? `Mean of ${s.scored_experiments} scored experiment(s)` : "No scored experiments yet") : " "}
        />
        <StatTile
          label="Total experiments"
          icon={<FlaskConical className="size-4" />}
          loading={!s && summary.loading}
          value={s?.total_experiments ?? "—"}
          sub={s ? `${s.partially_resilient} partially resilient` : " "}
        />
        <StatTile
          label="Resilient"
          icon={<ShieldCheck className="size-4" />}
          loading={!s && summary.loading}
          value={s?.resilient ?? "—"}
          sub="Classification RESILIENT"
        />
        <StatTile
          label="Non-resilient"
          icon={<ShieldAlert className="size-4" />}
          loading={!s && summary.loading}
          value={s?.non_resilient ?? "—"}
          sub="Classification NON_RESILIENT"
        />
      </div>

      <div className="mt-4 grid gap-4 xl:grid-cols-3">
        <Card className="xl:col-span-2">
          <CardHeader
            title="Resilience trend"
            description="Overall score per experiment in execution order (from stacktester/resilience.py)."
          />
          <CardBody>
            {!s ? (
              <Skeleton className="h-64 w-full" />
            ) : s.trend.length ? (
              <ScoreTrendChart data={s.trend} />
            ) : (
              <EmptyState
                title="No scored experiments yet"
                description="Run an experiment to start a trend. Inconclusive or not-applicable results have no overall score and are not plotted."
                className="h-64"
              />
            )}
          </CardBody>
        </Card>
        <InfraCard />
      </div>

      <Card className="mt-4">
        <CardHeader
          title="Recent experiments"
          description="Health status (API health check) and resilience classification are separate signals."
          actions={
            <Link to="/experiments" className="text-xs text-accent hover:underline">
              View all
            </Link>
          }
        />
        {!s ? (
          <div className="space-y-2 p-4">
            {[0, 1, 2].map((i) => <Skeleton key={i} className="h-8 w-full" />)}
          </div>
        ) : s.recent_experiments.length ? (
          <ExperimentsTable rows={s.recent_experiments} compact />
        ) : (
          <EmptyState
            icon={<FlaskConical className="size-5" />}
            title="No experiments have been executed"
            description="Results appear here after the executor finishes a run started from this dashboard or from run_executor.py."
            action={<Link to="/new"><Button size="sm">Configure an experiment</Button></Link>}
          />
        )}
      </Card>

      <div className="mt-4 grid gap-4 lg:grid-cols-2">
        <Card>
          <CardHeader title="Latest RCA findings" description="Executive summaries from Resilience Analysis Agent reports." icon={<FileText className="size-4" />} />
          <CardBody className="space-y-3">
            {!s ? (
              <Skeleton className="h-24 w-full" />
            ) : s.latest_findings.length ? (
              s.latest_findings.map((f) => (
                <Link
                  key={f.report_id}
                  to={`/experiments/${encodeURIComponent(f.id)}#rca`}
                  className="block rounded-md border border-line bg-panel-2 p-3 transition-colors hover:border-line-strong"
                >
                  <div className="mb-1.5 flex items-center justify-between gap-2">
                    <span className="truncate font-mono text-xs text-ink">{f.experiment_id}</span>
                    <ClassificationBadge value={f.classification} />
                  </div>
                  <p className="line-clamp-3 text-[13px] text-ink-2">
                    {f.executive_summary ?? "The report has no Executive Summary section."}
                  </p>
                  <p className="mt-1.5 text-[11px] text-ink-3">Generated {fmtRelative(f.generated_at)}</p>
                </Link>
              ))
            ) : (
              <EmptyState title="No RCA reports yet" description="After an experiment is executed, open the Resilience Analysis Agent and click Start Analysis to generate its report (requires OPENAI_API_KEY)." />
            )}
          </CardBody>
        </Card>
        <Card>
          <CardHeader title="Agent activity" description="Planner, executor and analyzer events recorded by this dashboard." icon={<Bot className="size-4" />} />
          <CardBody>
            {!s ? (
              <Skeleton className="h-24 w-full" />
            ) : s.activity.length ? (
              <ul className="space-y-2.5">
                {s.activity.slice(0, 8).map((a, i) => <ActivityRow key={i} a={a} />)}
              </ul>
            ) : (
              <EmptyState title="No agent activity recorded" description="Activity is logged when agents are run from the dashboard. CLI runs are not tracked here." />
            )}
          </CardBody>
        </Card>
      </div>
    </>
  );
}

function ActiveRun({ jobId }: { jobId: string }) {
  const job = useApi(() => api.job(jobId), [jobId], { intervalMs: 2000 });
  if (!job.data) return null;
  return (
    <Card className="mb-4 border-accent/30">
      <CardHeader
        title="Experiment run in progress"
        description={jobId}
        actions={<Link to={`/new?job=${encodeURIComponent(jobId)}`} className="text-xs text-accent hover:underline">Open live view</Link>}
      />
      <CardBody>
        <JobMonitor job={job.data} showLogs={false} />
      </CardBody>
    </Card>
  );
}

function InfraCard() {
  const { infra, backend } = useHealth();
  return (
    <Card>
      <CardHeader
        title="Infrastructure status"
        description={infra.data ? `Checked ${fmtRelative(infra.data.checked_at)}` : "Live checks"}
        actions={<Link to="/infrastructure" className="text-xs text-accent hover:underline">Details</Link>}
      />
      <CardBody className="space-y-1">
        {backend.error ? (
          <EmptyState title="Unavailable" description="The control-plane API is offline." className="py-6" />
        ) : !infra.data ? (
          [0, 1, 2, 3, 4].map((i) => <Skeleton key={i} className="mb-2 h-9 w-full" />)
        ) : (
          infra.data.components.map((c) => (
            <div key={c.id} className="flex items-center justify-between gap-2 border-b border-line py-2 last:border-0">
              <div className="min-w-0">
                <div className="truncate text-[13px] text-ink">{c.name}</div>
                <div className="truncate text-[11px] text-ink-3">{c.application.detail ?? "—"}</div>
              </div>
              <div className="flex shrink-0 flex-col items-end gap-1">
                <AppStatusBadge value={c.application.status} />
                <ContainerBadge value={c.container} />
              </div>
            </div>
          ))
        )}
        {infra.data && !infra.data.docker.available ? (
          <p className="pt-1 text-[11px] text-ink-3">Container state unknown: {infra.data.docker.reason}</p>
        ) : null}
      </CardBody>
    </Card>
  );
}

function ActivityRow({ a }: { a: ActivityEntry }) {
  const label = {
    planner: "Resilience Planning Agent",
    executor: "Resilience Test Executor",
    analyzer: "Resilience Analysis Agent",
  }[a.agent] ?? a.agent;
  const link = a.ref.run_id && a.ref.experiment_id
    ? `/experiments/${encodeURIComponent(`${a.ref.run_id}__${a.ref.experiment_id}`)}`
    : a.ref.plan_id ? `/agents?plan=${encodeURIComponent(a.ref.plan_id)}` : null;
  const body = (
    <div className="flex items-start justify-between gap-3">
      <div className="min-w-0">
        <div className="text-[13px] text-ink">
          {label} <span className="text-ink-3">· {humanize(a.action)}</span>
        </div>
        {a.detail ? <div className="truncate text-xs text-ink-3">{a.detail}</div> : null}
      </div>
      <div className="flex shrink-0 flex-col items-end gap-1">
        <JobStatusBadge value={a.status} />
        <span className="text-[11px] text-ink-3">{fmtRelative(a.timestamp)}</span>
      </div>
    </div>
  );
  return <li>{link ? <Link to={link} className="block hover:opacity-90">{body}</Link> : body}</li>;
}
