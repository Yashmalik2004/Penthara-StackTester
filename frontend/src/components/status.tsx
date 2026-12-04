import {
  AlertTriangle, CheckCircle2, CircleDashed, CircleHelp, CircleSlash, Container, Loader2, MinusCircle,
  ShieldAlert, ShieldCheck, ShieldQuestion, XCircle,
} from "lucide-react";
import { Badge, type Tone } from "@/components/ui/badge";
import type { Classification, ComponentHealth, ContainerView, JobStatus } from "@/lib/types";
import { planStatusInfo } from "@/lib/planStatus";

const CLASSIFICATION: Record<Classification, { tone: Tone; label: string; Icon: typeof ShieldCheck }> = {
  RESILIENT: { tone: "good", label: "Resilient", Icon: ShieldCheck },
  PARTIALLY_RESILIENT: { tone: "warn", label: "Partially resilient", Icon: ShieldAlert },
  NON_RESILIENT: { tone: "critical", label: "Non-resilient", Icon: ShieldAlert },
  INCONCLUSIVE: { tone: "neutral", label: "Inconclusive", Icon: ShieldQuestion },
  NOT_APPLICABLE: { tone: "neutral", label: "Not applicable", Icon: CircleSlash },
};

export function classificationTone(c: Classification | null | undefined): Tone {
  return c ? CLASSIFICATION[c]?.tone ?? "neutral" : "neutral";
}

/** Resilience classification from stacktester/resilience.py. */
export function ClassificationBadge({ value, showRaw }: { value: Classification | null | undefined; showRaw?: boolean }) {
  if (!value) return <Badge tone="neutral">Not assessed</Badge>;
  const c = CLASSIFICATION[value] ?? { tone: "neutral" as Tone, label: value, Icon: CircleHelp };
  return (
    <Badge tone={c.tone} title={`Resilience: ${value}`}>
      <c.Icon className="size-3" aria-hidden />
      {showRaw ? value : c.label}
    </Badge>
  );
}

/** Health-check status from the executor (API /health snapshot during the fault). */
export function HealthBadge({ value }: { value: string | null | undefined }) {
  const map: Record<string, { tone: Tone; Icon: typeof CheckCircle2 }> = {
    healthy: { tone: "good", Icon: CheckCircle2 },
    degraded: { tone: "warn", Icon: AlertTriangle },
    failed: { tone: "critical", Icon: XCircle },
  };
  if (!value) return <Badge tone="neutral">Unknown</Badge>;
  const m = map[value] ?? { tone: "neutral" as Tone, Icon: CircleHelp };
  return (
    <Badge tone={m.tone} title={`Health check: ${value}`}>
      <m.Icon className="size-3" aria-hidden />
      {value.toUpperCase()}
    </Badge>
  );
}

export function AppStatusBadge({ value }: { value: ComponentHealth["application"]["status"] }) {
  const map = {
    healthy: { tone: "good", label: "Healthy", Icon: CheckCircle2 },
    degraded: { tone: "warn", label: "Degraded", Icon: AlertTriangle },
    down: { tone: "critical", label: "Down", Icon: XCircle },
    unreachable: { tone: "critical", label: "Unreachable", Icon: XCircle },
    unknown: { tone: "neutral", label: "Unknown", Icon: CircleHelp },
  } as const;
  const m = map[value] ?? map.unknown;
  return (
    <Badge tone={m.tone}>
      <m.Icon className="size-3" aria-hidden />
      {m.label}
    </Badge>
  );
}

export function ContainerBadge({ value }: { value: ContainerView }) {
  if (!value.available) {
    return (
      <Badge tone="neutral" title={value.reason ?? undefined}>
        <CircleHelp className="size-3" aria-hidden /> Unknown
      </Badge>
    );
  }
  const running = value.state === "running";
  const tone: Tone = !running
    ? value.state === "not_created" ? "neutral" : "critical"
    : value.health === "unhealthy" ? "critical" : value.health === "starting" ? "warn" : "good";
  const label = running
    ? value.health ? `Running · ${value.health}` : "Running"
    : value.state === "not_created" ? "Not created" : value.state.charAt(0).toUpperCase() + value.state.slice(1);
  return (
    <Badge tone={tone} title={value.status_text}>
      <Container className="size-3" aria-hidden /> {label}
    </Badge>
  );
}

export function JobStatusBadge({ value }: { value: JobStatus | string }) {
  const map: Record<string, { tone: Tone; Icon: typeof CheckCircle2; spin?: boolean }> = {
    queued: { tone: "neutral", Icon: CircleDashed },
    running: { tone: "accent", Icon: Loader2, spin: true },
    started: { tone: "neutral", Icon: CircleDashed },
    generating: { tone: "accent", Icon: Loader2, spin: true },
    completed: { tone: "good", Icon: CheckCircle2 },
    failed: { tone: "critical", Icon: XCircle },
    interrupted: { tone: "serious", Icon: MinusCircle },
    draft: { tone: "neutral", Icon: CircleDashed },
    approved: { tone: "good", Icon: CheckCircle2 },
    executed: { tone: "accent", Icon: CheckCircle2 },
    missing: { tone: "neutral", Icon: CircleDashed },
    cancelled: { tone: "neutral", Icon: CircleSlash },
  };
  const m = map[value] ?? { tone: "neutral" as Tone, Icon: CircleHelp };
  return (
    <Badge tone={m.tone}>
      <m.Icon className={`size-3 ${m.spin ? "animate-spin" : ""}`} aria-hidden />
      {value.charAt(0).toUpperCase() + value.slice(1)}
    </Badge>
  );
}

/** Plan status badge with a tooltip explaining the lifecycle state. */
export function PlanStatusBadge({ value }: { value: string }) {
  return (
    <span title={planStatusInfo(value).hint} className="shrink-0">
      <JobStatusBadge value={value} />
    </span>
  );
}

export function StatusDot({ tone }: { tone: Tone }) {
  const c = {
    good: "bg-good", warn: "bg-warn", serious: "bg-serious", critical: "bg-critical",
    neutral: "bg-ink-3", accent: "bg-accent",
  }[tone];
  return <span className={`inline-block size-2 shrink-0 rounded-full ${c}`} aria-hidden />;
}
