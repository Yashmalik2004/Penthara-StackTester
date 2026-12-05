import { CheckCircle2, Circle, Loader2, XCircle } from "lucide-react";
import { useEffect, useRef } from "react";
import { Progress } from "@/components/ui/feedback";
import type { Job } from "@/lib/types";
import { humanize } from "@/lib/format";
import { cn } from "@/lib/utils";
import { JobStatusBadge } from "./status";

const VISIBLE_STAGES = [
  "loading_plan", "cooldown", "preflight", "baseline", "injecting_fault", "during_fault",
  "health_check", "cleanup", "recovery", "collecting_evidence", "verifying_cleanup", "summarizing",
];

export function JobMonitor({ job, showLogs = true }: { job: Job; showLogs?: boolean }) {
  const logRef = useRef<HTMLPreElement>(null);
  useEffect(() => {
    const el = logRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [job.logs?.length]);

  const isExec = job.kind === "execution";
  const current = job.stage ?? "queued";
  const currentIdx = VISIBLE_STAGES.indexOf(current);
  const finished = job.status === "completed" || job.status === "failed" || job.status === "cancelled";

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-[13px]">
        <JobStatusBadge value={job.status} />
        <span className="text-ink-3">
          Stage: <span className="text-ink">{humanize(current)}</span>
        </span>
        {isExec && job.total_experiments > 0 ? (
          <span className="text-ink-3">
            Experiments:{" "}
            <span className="tabular-nums text-ink">
              {job.completed_experiments}/{job.total_experiments}
            </span>
          </span>
        ) : null}
        {job.current_experiment ? (
          <span className="truncate font-mono text-xs text-ink-2">{job.current_experiment}</span>
        ) : null}
        {job.kind !== "analysis" && job.kind !== "batch" ? <span className="ml-auto tabular-nums text-ink-3">{Math.round(job.progress * 100)}%</span> : null}
      </div>
      {job.kind !== "analysis" && job.kind !== "batch" ? <Progress value={job.progress} /> : null}

      {isExec ? (
        <ol className="grid grid-cols-3 gap-1.5 sm:grid-cols-5 lg:grid-cols-9">
          {VISIBLE_STAGES.map((s, i) => {
            const done = job.status === "completed" || (currentIdx > -1 && i < currentIdx);
            const active = !finished && s === current;
            const failedHere = job.status === "failed" && s === current;
            return (
              <li
                key={s}
                className={cn(
                  "flex items-center gap-1.5 rounded border px-2 py-1.5 text-[11px]",
                  active ? "border-accent/50 bg-accent-soft text-ink" : "border-line text-ink-3",
                  done && "text-ink-2",
                )}
              >
                {failedHere ? (
                  <XCircle className="size-3 text-critical" />
                ) : active ? (
                  <Loader2 className="size-3 animate-spin text-accent" />
                ) : done ? (
                  <CheckCircle2 className="size-3 text-good" />
                ) : (
                  <Circle className="size-3" />
                )}
                <span className="truncate">{humanize(s)}</span>
              </li>
            );
          })}
        </ol>
      ) : null}

      {job.error ? (
        <p className="rounded border border-critical/30 bg-critical/5 px-3 py-2 text-xs break-words text-ink-2">
          {job.error}
        </p>
      ) : null}

      {showLogs ? (
        <div>
          <div className="mb-1.5 flex items-center justify-between text-xs text-ink-3">
            <span>Execution log</span>
            <span className="tabular-nums">{job.log_count} lines{!finished ? " · refreshing every 1.5 s" : ""}</span>
          </div>
          <pre
            ref={logRef}
            className="h-64 overflow-auto rounded-md border border-line bg-canvas p-3 font-mono text-[11.5px] leading-[1.6] text-ink-2"
          >
            {job.logs?.length ? job.logs.join("\n") : "Waiting for output…"}
          </pre>
        </div>
      ) : null}
    </div>
  );
}
