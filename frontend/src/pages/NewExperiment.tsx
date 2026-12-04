import { ArrowRight, FlaskConical, Play, RotateCcw } from "lucide-react";
import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { JobMonitor } from "@/components/JobMonitor";
import { PageHeader } from "@/components/PageHeader";
import { Button } from "@/components/ui/button";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { ConfirmDialog } from "@/components/ui/dialog";
import { Callout, ErrorState, Skeleton } from "@/components/ui/feedback";
import { Field, Input, Select, Textarea } from "@/components/ui/form";
import { useToast } from "@/components/ui/toast";
import { api } from "@/lib/api";
import { useApi } from "@/lib/hooks";
import type { Catalog, FaultType, Job } from "@/lib/types";
import { useJob } from "@/lib/useJob";

// Starting values only; every parameter is editable and sent explicitly.
const PARAM_DEFAULTS: Record<string, number> = {
  latency_ms: 300, jitter_ms: 50, rate_kb: 10, timeout_ms: 3000,
  average_size: 10, size_variation: 5, delay_us: 50000,
};
const PARAM_LABELS: Record<string, string> = {
  latency_ms: "Latency (ms)", jitter_ms: "Jitter (ms)", rate_kb: "Bandwidth limit (KB/s)",
  timeout_ms: "Timeout (ms)", average_size: "Average slice size (bytes)",
  size_variation: "Size variation (bytes)", delay_us: "Delay between slices (µs)",
};

const STAGES_TEXT = [
  "Baseline: 3 PUT/GET probe cycles",
  "Inject the fault through Toxiproxy",
  "Probe every 2 s for the fault duration",
  "Health check, then remove the fault (always attempted)",
  "Recovery: probe every 2 s (at least 3 cycles; stop after 2 healthy cycles or 30 s)",
  "Metrics, resilience score, Analyzer RCA",
];

export default function NewExperiment() {
  const catalog = useApi(api.catalog, []);
  const [params, setParams] = useSearchParams();
  const jobId = params.get("job");

  return (
    <>
      <PageHeader
        title="New experiment"
        description="Configure a single fault experiment. It is executed by the existing Resilience Test Executor workflow as a one-experiment plan."
      />
      {catalog.error ? <ErrorState error={catalog.error} onRetry={catalog.reload} /> : null}
      {!catalog.data && catalog.loading ? <Skeleton className="h-96" /> : null}
      {catalog.data ? (
        <ExperimentForm
          catalog={catalog.data}
          jobId={jobId}
          onJob={(id) => {
            const next = new URLSearchParams(params);
            if (id) next.set("job", id); else next.delete("job");
            setParams(next, { replace: true });
          }}
        />
      ) : null}
    </>
  );
}

function ExperimentForm({ catalog, jobId, onJob }: { catalog: Catalog; jobId: string | null; onJob: (id: string | null) => void }) {
  const toast = useToast();
  const [name, setName] = useState("Redis latency check");
  const [target, setTarget] = useState(catalog.targets[0]?.name ?? "");
  const [fault, setFault] = useState<FaultType>("latency");
  const [duration, setDuration] = useState(15);
  const [values, setValues] = useState<Record<string, number | "">>({ ...PARAM_DEFAULTS });
  const [risk, setRisk] = useState<"low" | "medium" | "high">("low");
  const [rationale, setRationale] = useState("");
  const [expected, setExpected] = useState("");
  const [confirm, setConfirm] = useState(false);
  const [starting, setStarting] = useState(false);
  const [resultLink, setResultLink] = useState<string>();

  const faultDef = catalog.fault_types.find((f) => f.name === fault);
  const { job, error: jobError } = useJob(jobId, async (j: Job) => {
    if (j.status === "completed") {
      toast({ tone: "success", title: "Experiment finished", description: j.job_id });
      try {
        const run = await api.run(j.ref.run_id);
        const exp = run.results[0]?.experiment_id;
        if (exp) setResultLink(`/experiments/${encodeURIComponent(`${run.run_id}__${exp}`)}`);
      } catch {
        /* link is optional */
      }
    } else {
      toast({ tone: "error", title: "Experiment run failed", description: j.error ?? undefined });
    }
  });

  const errors = useMemo(() => {
    const e: Record<string, string> = {};
    if (!/^[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}$/.test(name.trim())) e.name = "Letters, digits, spaces, '.', '_' or '-' (max 80).";
    if (!Number.isInteger(duration) || duration < 1 || duration > catalog.max_duration_seconds)
      e.duration = `Whole seconds between 1 and ${catalog.max_duration_seconds}.`;
    for (const p of faultDef?.parameters ?? []) {
      const v = values[p.name];
      if (p.required && (v === "" || v === undefined)) e[p.name] = "Required.";
      else if (v !== "" && v !== undefined && (!Number.isInteger(v) || v < 0)) e[p.name] = "Must be a non-negative integer.";
    }
    return e;
  }, [name, duration, values, faultDef, catalog.max_duration_seconds]);

  const payload = useMemo(() => {
    const body: Record<string, unknown> = {
      name: name.trim(), target_service: target, fault_type: fault, duration_seconds: duration, risk_level: risk,
    };
    for (const p of faultDef?.parameters ?? []) {
      const v = values[p.name];
      if (v !== "" && v !== undefined) body[p.name] = v;
    }
    if (rationale.trim()) body.rationale = rationale.trim();
    if (expected.trim()) body.expected_impact = expected.trim();
    return body;
  }, [name, target, fault, duration, risk, values, faultDef, rationale, expected]);

  const running = job && (job.status === "running" || job.status === "queued");
  const valid = Object.keys(errors).length === 0;

  const launch = async () => {
    setStarting(true);
    setResultLink(undefined);
    try {
      const j = await api.createExperiment(payload);
      onJob(j.job_id);
      setConfirm(false);
      toast({ tone: "info", title: "Experiment started", description: j.job_id });
    } catch (e) {
      toast({ tone: "error", title: "Could not start experiment", description: (e as Error).message });
    } finally {
      setStarting(false);
    }
  };

  return (
    <div className="grid gap-4 xl:grid-cols-5">
      <Card className="xl:col-span-3">
        <CardHeader title="Configuration" description="Fault types and targets come from the backend models (FaultType, Toxiproxy proxy map)." icon={<FlaskConical className="size-4" />} />
        <CardBody className="space-y-4">
          <div className="grid gap-4 md:grid-cols-2">
            <Field label="Experiment name" htmlFor="name" error={errors.name}>
              <Input id="name" value={name} onChange={(e) => setName(e.target.value)} maxLength={80} />
            </Field>
            <Field label="Target service" htmlFor="target" hint="Toxiproxy proxy name">
              <Select id="target" value={target} onChange={(e) => setTarget(e.target.value)}>
                {catalog.targets.map((t) => (
                  <option key={t.name} value={t.name}>{t.name} ({t.toxiproxy_api})</option>
                ))}
              </Select>
            </Field>
            <Field label="Fault type" htmlFor="fault">
              <Select id="fault" value={fault} onChange={(e) => setFault(e.target.value as FaultType)}>
                {catalog.fault_types.map((f) => <option key={f.name} value={f.name}>{f.name}</option>)}
              </Select>
            </Field>
            <Field label="Fault duration (seconds)" htmlFor="duration" error={errors.duration} hint={`1–${catalog.max_duration_seconds} s`}>
              <Input
                id="duration" type="number" min={1} max={catalog.max_duration_seconds} value={Number.isNaN(duration) ? "" : duration}
                onChange={(e) => setDuration(e.target.valueAsNumber)}
              />
            </Field>
          </div>

          <div>
            <div className="mb-2 text-xs font-medium text-ink-2">Fault parameters</div>
            {faultDef?.parameters.length ? (
              <div className="grid gap-4 md:grid-cols-3">
                {faultDef.parameters.map((p) => (
                  <Field key={p.name} label={`${PARAM_LABELS[p.name] ?? p.name}${p.required ? "" : " (optional)"}`} htmlFor={p.name} error={errors[p.name]} hint={p.description.replace(/^\[\w+\]\s*/, "")}>
                    <Input
                      id={p.name} type="number" min={0}
                      value={values[p.name] ?? ""}
                      onChange={(e) => setValues((v) => ({ ...v, [p.name]: e.target.value === "" ? "" : e.target.valueAsNumber }))}
                    />
                  </Field>
                ))}
              </div>
            ) : (
              <p className="text-[13px] text-ink-3">A partition disables the proxy entirely; it has no parameters.</p>
            )}
          </div>

          <div className="grid gap-4 md:grid-cols-3">
            <Field label="Risk level" htmlFor="risk">
              <Select id="risk" value={risk} onChange={(e) => setRisk(e.target.value as typeof risk)}>
                <option value="low">low</option><option value="medium">medium</option><option value="high">high</option>
              </Select>
            </Field>
            <div className="md:col-span-2">
              <Field label="Hypothesis / rationale (optional)" htmlFor="rationale">
                <Input id="rationale" value={rationale} onChange={(e) => setRationale(e.target.value)} maxLength={1000} placeholder="Why this experiment is valuable" />
              </Field>
            </div>
          </div>
          <Field label="Expected impact (optional)" htmlFor="expected">
            <Textarea id="expected" rows={2} className="font-sans text-sm" value={expected} onChange={(e) => setExpected(e.target.value)} maxLength={1000} />
          </Field>
        </CardBody>
      </Card>

      <div className="space-y-4 xl:col-span-2">
        <Card>
          <CardHeader title="Configuration preview" description="Request body for POST /api/experiments" />
          <CardBody className="space-y-3">
            <pre className="max-h-64 overflow-auto rounded-md border border-line bg-canvas p-3 font-mono text-[11.5px] text-ink-2">
              {JSON.stringify(payload, null, 2)}
            </pre>
            <ol className="space-y-1 text-xs text-ink-3">
              {STAGES_TEXT.map((s, i) => <li key={i}>{i + 1}. {s}</li>)}
            </ol>
            <div className="flex items-center justify-between gap-2 pt-1">
              <span className="text-xs text-ink-3">≈ {duration > 0 ? duration + 10 : "—"} s plus RCA generation</span>
              <Button variant="primary" disabled={!valid || !!running} onClick={() => setConfirm(true)}>
                <Play className="size-3.5" /> Run experiment
              </Button>
            </div>
          </CardBody>
        </Card>
      </div>

      <div className="xl:col-span-5">
        {jobError && !job ? <ErrorState error={jobError} /> : null}
        {job ? (
          <Card>
            <CardHeader
              title="Execution"
              description={job.job_id}
              actions={
                <>
                  {resultLink ? (
                    <Link to={resultLink}><Button size="sm" variant="primary">View results <ArrowRight className="size-3.5" /></Button></Link>
                  ) : null}
                  {!running ? (
                    <Button size="sm" variant="outline" onClick={() => { onJob(null); setResultLink(undefined); }}>
                      <RotateCcw className="size-3.5" /> Clear
                    </Button>
                  ) : null}
                </>
              }
            />
            <CardBody>
              <JobMonitor job={job} />
              {job.status === "completed" ? (
                <Callout tone="neutral" className="mt-3">
                  Results and the RCA report (if generated) are stored in <code className="font-mono">data/runs/</code> and listed on the Experiments page.
                </Callout>
              ) : null}
            </CardBody>
          </Card>
        ) : null}
      </div>

      <ConfirmDialog
        open={confirm}
        onOpenChange={setConfirm}
        title="Launch experiment?"
        description="This injects a real fault into the local stack through Toxiproxy. The executor removes it after the configured duration."
        confirmLabel="Inject fault"
        tone="danger"
        busy={starting}
        onConfirm={launch}
      >
        <dl className="grid grid-cols-2 gap-y-1.5 text-[13px]">
          <dt className="text-ink-3">Target</dt><dd className="text-ink">{target}</dd>
          <dt className="text-ink-3">Fault</dt><dd className="text-ink">{fault}</dd>
          <dt className="text-ink-3">Duration</dt><dd className="text-ink">{duration} s</dd>
          {(faultDef?.parameters ?? []).map((p) => (
            <div key={p.name} className="contents">
              <dt className="text-ink-3">{PARAM_LABELS[p.name] ?? p.name}</dt>
              <dd className="font-mono text-ink">{values[p.name] === "" ? "—" : values[p.name]}</dd>
            </div>
          ))}
        </dl>
      </ConfirmDialog>
    </div>
  );
}
