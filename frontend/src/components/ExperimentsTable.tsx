import { useNavigate } from "react-router";
import type { ExperimentSummary } from "@/lib/types";
import { fmtNum, fmtScore, fmtTime } from "@/lib/format";
import { Badge } from "@/components/ui/badge";
import { analysisStatusInfo } from "@/lib/analysisState";
import { ClassificationBadge, HealthBadge } from "./status";

export function ExperimentsTable({ rows, compact }: { rows: ExperimentSummary[]; compact?: boolean }) {
  const navigate = useNavigate();
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[880px] text-[13px]">
        <thead>
          <tr className="border-b border-line text-left text-xs text-ink-3">
            <th className="px-4 py-2 font-medium">Experiment</th>
            <th className="px-3 py-2 font-medium">Target</th>
            <th className="px-3 py-2 font-medium">Fault</th>
            {!compact ? <th className="px-3 py-2 text-right font-medium">Duration</th> : null}
            <th className="px-3 py-2 text-right font-medium">Score</th>
            <th className="px-3 py-2 font-medium">Resilience</th>
            <th className="px-3 py-2 font-medium">Health</th>
            <th className="px-3 py-2 font-medium">Analysis</th>
            <th className="px-4 py-2 font-medium">Executed</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr
              key={r.id}
              tabIndex={0}
              onClick={() => navigate(`/experiments/${encodeURIComponent(r.id)}`)}
              onKeyDown={(e) => e.key === "Enter" && navigate(`/experiments/${encodeURIComponent(r.id)}`)}
              className="cursor-pointer border-b border-line last:border-0 hover:bg-panel-2 focus:bg-panel-2 focus:outline-none"
            >
              <td className="max-w-[260px] px-4 py-2.5">
                <div className="truncate font-mono text-[12.5px] text-ink">{r.experiment_id}</div>
                {!compact ? (
                  <div className="mt-0.5 flex items-center gap-1.5 truncate text-[11px] text-ink-3">
                    {r.source === "legacy" ? <Badge tone="neutral">CLI</Badge> : null}
                    {r.run_name}
                  </div>
                ) : null}
              </td>
              <td className="px-3 py-2.5 text-ink-2">{r.target_service}</td>
              <td className="px-3 py-2.5 text-ink-2">{r.fault_type}</td>
              {!compact ? (
                <td className="px-3 py-2.5 text-right tabular-nums text-ink-2">
                  {r.duration_seconds !== null ? `${r.duration_seconds} s` : `${fmtNum(r.actual_duration_seconds, 1)} s*`}
                </td>
              ) : null}
              <td className="px-3 py-2.5 text-right font-medium tabular-nums text-ink">{fmtScore(r.overall_score)}</td>
              <td className="px-3 py-2.5"><ClassificationBadge value={r.classification} /></td>
              <td className="px-3 py-2.5"><HealthBadge value={r.health_status} /></td>
              <td className="whitespace-nowrap px-3 py-2.5">
                <Badge tone={analysisStatusInfo(r.analysis_status).tone}>{analysisStatusInfo(r.analysis_status).label}</Badge>
              </td>
              <td className="whitespace-nowrap px-4 py-2.5 text-ink-3">{fmtTime(r.started_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
