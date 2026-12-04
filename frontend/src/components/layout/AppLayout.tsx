import { WifiOff } from "lucide-react";
import { useState } from "react";
import { Outlet } from "react-router";
import { useHealth } from "@/lib/health";
import { Sidebar } from "./Sidebar";
import { Topbar } from "./Topbar";

export function AppLayout() {
  const [open, setOpen] = useState(false);
  const { backend } = useHealth();
  return (
    <div className="min-h-full">
      <Sidebar open={open} onClose={() => setOpen(false)} />
      <div className="lg:pl-60">
        <Topbar onMenu={() => setOpen(true)} />
        {backend.error ? (
          <div className="flex items-center gap-2 border-b border-critical/30 bg-critical/10 px-4 py-2 text-[13px] text-ink-2 lg:px-6">
            <WifiOff className="size-4 shrink-0 text-critical" aria-hidden />
            Cannot reach the control-plane API. Start it from the repository root with
            <code className="rounded bg-panel-3 px-1.5 py-0.5 font-mono text-xs text-ink">
              uvicorn stacktester.server.main:app --port 8090
            </code>
          </div>
        ) : null}
        <main className="mx-auto max-w-[1400px] px-4 py-6 lg:px-6">
          <Outlet />
        </main>
      </div>
    </div>
  );
}
