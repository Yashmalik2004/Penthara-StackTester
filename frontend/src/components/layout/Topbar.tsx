import { Menu, RefreshCw, UserCircle2 } from "lucide-react";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { StatusDot } from "@/components/status";
import { useHealth } from "@/lib/health";
import { useRefresh } from "@/lib/refresh";
import { fmtRelative } from "@/lib/format";
import { PRODUCT_NAME } from "@/lib/product";
import type { Tone } from "@/components/ui/badge";

export function Topbar({ onMenu }: { onMenu: () => void }) {
  const { backend, infra } = useHealth();
  const refresh = useRefresh();
  const [spinning, setSpinning] = useState(false);

  const backendTone: Tone = backend.error ? "critical" : backend.data ? "good" : "neutral";
  const backendLabel = backend.error ? "API offline" : backend.data ? "API connected" : "Connecting…";

  let infraTone: Tone = "neutral";
  let infraLabel = "Infrastructure unknown";
  if (backend.error) {
    infraLabel = "Infrastructure unknown";
  } else if (infra.error) {
    infraTone = "critical";
    infraLabel = "Health check failed";
  } else if (infra.data) {
    const o = infra.data.overall;
    infraTone = o === "healthy" ? "good" : o === "degraded" ? "warn" : "critical";
    infraLabel = o === "healthy" ? "Infrastructure healthy" : o === "degraded" ? "Infrastructure degraded" : "Infrastructure unreachable";
  }
  const faults = infra.data?.active_faults.length ?? 0;

  return (
    <header className="sticky top-0 z-20 flex h-14 items-center gap-3 border-b border-line bg-canvas/95 px-4 backdrop-blur lg:px-6">
      <Button variant="ghost" size="icon" className="lg:hidden" onClick={onMenu} aria-label="Open menu">
        <Menu className="size-4" />
      </Button>
      <div className="flex min-w-0 items-center gap-2 text-[13px]">
        <span className="text-ink-3">Project</span>
        <span className="font-medium text-ink">{PRODUCT_NAME}</span>
      </div>

      <div className="ml-auto flex items-center gap-2">
        <div
          className="hidden items-center gap-2 rounded-md border border-line px-2.5 py-1.5 text-xs text-ink-2 sm:flex"
          title={backend.error?.message ?? (backend.data ? `Control plane v${backend.data.version}` : "")}
        >
          <StatusDot tone={backendTone} /> {backendLabel}
        </div>
        <div
          className="hidden items-center gap-2 rounded-md border border-line px-2.5 py-1.5 text-xs text-ink-2 md:flex"
          title={infra.data ? `Checked ${fmtRelative(infra.data.checked_at)}` : infra.error?.message}
        >
          <StatusDot tone={infraTone} /> {infraLabel}
          {faults ? <span className="text-warn">· {faults} active fault{faults > 1 ? "s" : ""}</span> : null}
        </div>
        <Button
          variant="outline"
          size="sm"
          onClick={() => {
            setSpinning(true);
            refresh();
            backend.reload();
            infra.reload();
            window.setTimeout(() => setSpinning(false), 700);
          }}
          aria-label="Refresh data"
        >
          <RefreshCw className={`size-3.5 ${spinning ? "animate-spin" : ""}`} />
          <span className="hidden sm:inline">Refresh</span>
        </Button>
        <div
          className="flex size-8 items-center justify-center rounded-full border border-line bg-panel-2 text-ink-3"
          title="Local user (authentication is not enabled)"
        >
          <UserCircle2 className="size-4.5" aria-hidden />
        </div>
      </div>
    </header>
  );
}
