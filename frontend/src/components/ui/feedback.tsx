import { AlertTriangle, Inbox, RotateCw } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";
import { Button } from "./button";

export function Skeleton({ className }: { className?: string }) {
  return <div className={cn("animate-pulse rounded bg-panel-3", className)} />;
}

export function EmptyState({
  icon, title, description, action, className,
}: { icon?: ReactNode; title: string; description?: ReactNode; action?: ReactNode; className?: string }) {
  return (
    <div className={cn("flex flex-col items-center justify-center px-6 py-10 text-center", className)}>
      <div className="mb-3 rounded-md border border-line bg-panel-2 p-2.5 text-ink-3">
        {icon ?? <Inbox className="size-5" />}
      </div>
      <p className="text-sm font-medium text-ink">{title}</p>
      {description ? <p className="mt-1 max-w-md text-[13px] text-ink-3">{description}</p> : null}
      {action ? <div className="mt-4">{action}</div> : null}
    </div>
  );
}

export function ErrorState({ error, onRetry, className }: { error: Error; onRetry?: () => void; className?: string }) {
  return (
    <div className={cn("flex items-start gap-3 rounded-md border border-critical/30 bg-critical/5 px-4 py-3", className)}>
      <AlertTriangle className="mt-0.5 size-4 shrink-0 text-critical" aria-hidden />
      <div className="min-w-0 flex-1">
        <p className="text-sm font-medium text-ink">Request failed</p>
        <p className="mt-0.5 break-words text-[13px] text-ink-2">{error.message}</p>
      </div>
      {onRetry ? (
        <Button variant="outline" size="sm" onClick={onRetry}>
          <RotateCw className="size-3.5" /> Retry
        </Button>
      ) : null}
    </div>
  );
}

export function Progress({ value, className }: { value: number; className?: string }) {
  const pct = Math.max(0, Math.min(100, value * 100));
  return (
    <div
      className={cn("h-1.5 w-full overflow-hidden rounded-full bg-panel-3", className)}
      role="progressbar"
      aria-valuenow={Math.round(pct)}
      aria-valuemin={0}
      aria-valuemax={100}
    >
      <div className="h-full rounded-full bg-accent transition-[width] duration-500" style={{ width: `${pct}%` }} />
    </div>
  );
}

export function Callout({
  tone = "neutral", icon, title, children, className,
}: { tone?: "neutral" | "warn" | "critical" | "accent"; icon?: ReactNode; title?: string; children?: ReactNode; className?: string }) {
  const tones = {
    neutral: "border-line bg-panel-2",
    warn: "border-warn/30 bg-warn/5",
    critical: "border-critical/30 bg-critical/5",
    accent: "border-accent/30 bg-accent-soft",
  } as const;
  return (
    <div className={cn("flex gap-2.5 rounded-md border px-3 py-2.5 text-[13px] text-ink-2", tones[tone], className)}>
      {icon ? <div className="mt-0.5 shrink-0">{icon}</div> : null}
      <div className="min-w-0">
        {title ? <p className="font-medium text-ink">{title}</p> : null}
        {children}
      </div>
    </div>
  );
}
