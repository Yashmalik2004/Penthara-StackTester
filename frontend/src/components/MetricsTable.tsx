import type { ExperimentMetrics, StageMetrics } from "@/lib/types";
import { fmtMs, fmtPct } from "@/lib/format";

const ROWS: [string, keyof StageMetrics, (v: number | null) => string][] = [
  ["Average latency (client)", "average_latency_ms", fmtMs],
  ["P95 latency (client)", "p95_latency_ms", fmtMs],
  ["Max latency (client)", "max_latency_ms", fmtMs],
  ["Average latency (application)", "average_app_latency_ms", fmtMs],
  ["Success rate", "success_rate", fmtPct],
  ["Error rate", "error_rate", fmtPct],
  ["Total requests", "total_requests", (v) => (v === null ? "—" : String(v))],
  ["Failed requests", "failed_requests", (v) => (v === null ? "—" : String(v))],
  ["Latency samples", "latency_samples", (v) => (v === null ? "—" : String(v))],
];

const TRUNCATED_ROW: (typeof ROWS)[number] = [
  "Cut at fault deadline (excluded)", "truncated_requests", (v) => (v == null ? "—" : String(v)),
];

export function MetricsTable({ metrics }: { metrics: ExperimentMetrics }) {
  const stages = ["baseline", "during_fault", "recovery"] as const;
  // Only shown when a stage actually had requests cut short at the deadline.
  const rows = stages.some((s) => (metrics[s].truncated_requests ?? 0) > 0) ? [...ROWS, TRUNCATED_ROW] : ROWS;
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[13px]">
        <thead>
          <tr className="border-b border-line-strong text-left text-xs text-ink-3">
            <th className="py-2 pr-3 font-medium">Metric</th>
            <th className="px-3 py-2 text-right font-medium">Baseline</th>
            <th className="px-3 py-2 text-right font-medium">During fault</th>
            <th className="py-2 pl-3 text-right font-medium">Recovery</th>
          </tr>
        </thead>
        <tbody>
          {rows.map(([label, key, fmt]) => (
            <tr key={key} className="border-b border-line last:border-0">
              <td className="py-1.5 pr-3 text-ink-2">{label}</td>
              {stages.map((s) => (
                <td key={s} className="px-3 py-1.5 text-right tabular-nums text-ink last:pr-0">
                  {fmt(metrics[s][key] as number | null)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
