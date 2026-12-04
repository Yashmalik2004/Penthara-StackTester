import type { HTMLAttributes } from "react";
import { cn } from "@/lib/utils";

export type Tone = "good" | "warn" | "serious" | "critical" | "neutral" | "accent";

const tones: Record<Tone, string> = {
  good: "border-good/35 bg-good/10 text-good",
  warn: "border-warn/35 bg-warn/10 text-warn",
  serious: "border-serious/35 bg-serious/10 text-serious",
  critical: "border-critical/40 bg-critical/10 text-critical",
  neutral: "border-line-strong bg-panel-3 text-ink-2",
  accent: "border-accent/35 bg-accent-soft text-accent",
};

export function Badge({ tone = "neutral", className, ...props }: HTMLAttributes<HTMLSpanElement> & { tone?: Tone }) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1 whitespace-nowrap rounded border px-1.5 py-0.5 text-[11px] font-medium leading-4",
        tones[tone],
        className,
      )}
      {...props}
    />
  );
}
