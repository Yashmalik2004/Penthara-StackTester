import { FlaskConical, Search, X } from "lucide-react";
import { useMemo, useState } from "react";
import { Link } from "react-router";
import { ExperimentsTable } from "@/components/ExperimentsTable";
import { PageHeader } from "@/components/PageHeader";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { EmptyState, ErrorState, Skeleton } from "@/components/ui/feedback";
import { Input, Select } from "@/components/ui/form";
import { api } from "@/lib/api";
import { humanize } from "@/lib/format";
import { useApi } from "@/lib/hooks";

const CLASSES = ["RESILIENT", "PARTIALLY_RESILIENT", "NON_RESILIENT", "INCONCLUSIVE", "NOT_APPLICABLE"];

export default function Experiments() {
  const list = useApi(api.experiments, [], { intervalMs: 30_000 });
  const [q, setQ] = useState("");
  const [target, setTarget] = useState("");
  const [fault, setFault] = useState("");
  const [cls, setCls] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");

  const rows = list.data ?? [];
  const targets = useMemo(() => [...new Set(rows.map((r) => r.target_service))].sort(), [rows]);
  const faults = useMemo(() => [...new Set(rows.map((r) => r.fault_type))].sort(), [rows]);

  const filtered = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const fromT = from ? new Date(`${from}T00:00:00`).getTime() : null;
    const toT = to ? new Date(`${to}T23:59:59.999`).getTime() : null;
    return rows.filter((r) => {
      if (needle && !`${r.experiment_id} ${r.run_name ?? ""} ${r.run_id}`.toLowerCase().includes(needle)) return false;
      if (target && r.target_service !== target) return false;
      if (fault && r.fault_type !== fault) return false;
      if (cls && (r.classification ?? "UNASSESSED") !== cls) return false;
      const t = r.started_at ? new Date(r.started_at).getTime() : null;
      if (fromT !== null && (t === null || t < fromT)) return false;
      if (toT !== null && (t === null || t > toT)) return false;
      return true;
    });
  }, [rows, q, target, fault, cls, from, to]);

  const active = q || target || fault || cls || from || to;
  const clear = () => { setQ(""); setTarget(""); setFault(""); setCls(""); setFrom(""); setTo(""); };

  return (
    <>
      <PageHeader
        title="Experiments"
        description="Every executed experiment, from dashboard runs (data/runs/) and the last CLI run (execution_report.json)."
        actions={<Link to="/new"><Button variant="primary" size="sm">New experiment</Button></Link>}
      />
      <Card>
        <div className="flex flex-wrap items-end gap-2 border-b border-line p-3">
          <div className="relative min-w-[220px] flex-1">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-ink-3" />
            <Input className="pl-8" placeholder="Search experiment ID or run" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search" />
          </div>
          <Select className="w-auto min-w-[140px]" value={target} onChange={(e) => setTarget(e.target.value)} aria-label="Target service">
            <option value="">All targets</option>
            {targets.map((t) => <option key={t} value={t}>{t}</option>)}
          </Select>
          <Select className="w-auto min-w-[140px]" value={fault} onChange={(e) => setFault(e.target.value)} aria-label="Fault type">
            <option value="">All faults</option>
            {faults.map((t) => <option key={t} value={t}>{t}</option>)}
          </Select>
          <Select className="w-auto min-w-[180px]" value={cls} onChange={(e) => setCls(e.target.value)} aria-label="Classification">
            <option value="">All classifications</option>
            {CLASSES.map((c) => <option key={c} value={c}>{humanize(c.toLowerCase())}</option>)}
            <option value="UNASSESSED">Not assessed</option>
          </Select>
          <label className="flex items-center gap-1.5 text-xs text-ink-3">
            From <Input type="date" className="w-auto" value={from} onChange={(e) => setFrom(e.target.value)} />
          </label>
          <label className="flex items-center gap-1.5 text-xs text-ink-3">
            To <Input type="date" className="w-auto" value={to} onChange={(e) => setTo(e.target.value)} />
          </label>
          {active ? <Button variant="ghost" size="sm" onClick={clear}><X className="size-3.5" /> Clear</Button> : null}
        </div>

        {list.error ? (
          <ErrorState error={list.error} onRetry={list.reload} className="m-3" />
        ) : !list.data ? (
          <div className="space-y-2 p-4">{[0, 1, 2, 3].map((i) => <Skeleton key={i} className="h-9" />)}</div>
        ) : filtered.length ? (
          <>
            <ExperimentsTable rows={filtered} />
            <div className="flex justify-between border-t border-line px-4 py-2 text-[11px] text-ink-3">
              <span>{filtered.length} of {rows.length} experiment(s)</span>
              {filtered.some((r) => r.duration_seconds === null) ? <span>* Actual run time; configured duration not stored for CLI runs</span> : null}
            </div>
          </>
        ) : rows.length ? (
          <EmptyState title="No experiments match the filters" action={<Button size="sm" onClick={clear}>Clear filters</Button>} />
        ) : (
          <EmptyState
            icon={<FlaskConical className="size-5" />}
            title="No experiments yet"
            description="Run an experiment from the dashboard or with run_executor.py."
            action={<Link to="/new"><Button size="sm">New experiment</Button></Link>}
          />
        )}
      </Card>
    </>
  );
}
