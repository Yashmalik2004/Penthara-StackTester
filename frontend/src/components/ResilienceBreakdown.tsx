import { Info } from "lucide-react";
import type { ResilienceAssessment } from "@/lib/types";
import { fmtScore, humanize } from "@/lib/format";
import { ClassificationBadge } from "./status";

const ORDER = ["availability", "performance", "recovery", "containment"];

/**
 * Displays the assessment produced by stacktester/resilience.py.
 * Nothing is recalculated here: scores, weights, overrides and notes are rendered as stored.
 */
export function ResilienceBreakdown({ assessment }: { assessment: ResilienceAssessment }) {
  const dims = ORDER.map((k) => assessment.dimension_evidence[k]).filter(Boolean);
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-x-6 gap-y-3">
        <div>
          <div className="text-xs text-ink-3">Overall score</div>
          <div className="text-3xl font-semibold tabular-nums text-ink">
            {fmtScore(assessment.overall_score)}
            <span className="ml-1 text-sm font-normal text-ink-3">/ 100</span>
          </div>
        </div>
        <div>
          <div className="mb-1 text-xs text-ink-3">Classification</div>
          <ClassificationBadge value={assessment.classification} showRaw />
        </div>
        <div className="text-xs text-ink-3">
          Methodology v{assessment.methodology_version}
        </div>
      </div>

      <div className="space-y-3">
        {dims.map((d) => (
          <div key={d.name}>
            <div className="mb-1 flex items-baseline justify-between gap-2 text-[13px]">
              <span className="text-ink">
                {humanize(d.name)} <span className="text-xs text-ink-3">· weight {Math.round(d.weight * 100)}%</span>
              </span>
              <span className="tabular-nums text-ink">{d.available ? fmtScore(d.score) : "Unavailable"}</span>
            </div>
            <div className="h-2 w-full overflow-hidden rounded-full bg-panel-3">
              {d.available && d.score !== null ? (
                <div className="h-full rounded-full bg-series" style={{ width: `${d.score}%` }} />
              ) : null}
            </div>
            {!d.available && d.reason_unavailable ? (
              <p className="mt-1 text-xs text-ink-3">{d.reason_unavailable}</p>
            ) : null}
            {d.notes.length ? (
              <ul className="mt-1 space-y-0.5 text-xs text-ink-3">
                {d.notes.map((n, i) => (
                  <li key={i}>{n}</li>
                ))}
              </ul>
            ) : null}
          </div>
        ))}
      </div>

      {assessment.overrides_applied.length || assessment.warnings.length ? (
        <div className="space-y-1.5 border-t border-line pt-3 text-xs">
          {assessment.overrides_applied.map((o, i) => (
            <p key={`o${i}`} className="text-warn">Override: {o}</p>
          ))}
          {assessment.warnings.map((w, i) => (
            <p key={`w${i}`} className="flex gap-1.5 text-ink-3">
              <Info className="mt-0.5 size-3 shrink-0" aria-hidden /> {w}
            </p>
          ))}
        </div>
      ) : null}
    </div>
  );
}
