import {
  Activity, Bot, FileText, FlaskConical, LayoutDashboard, PlusCircle, Server, Settings, X,
} from "lucide-react";
import { NavLink } from "react-router";
import { cn } from "@/lib/utils";
import { PRODUCT_NAME } from "@/lib/product";

const NAV = [
  { to: "/", label: "Overview", icon: LayoutDashboard, end: true },
  { to: "/agents", label: "AI Agents", icon: Bot },
  { to: "/new", label: "New Experiment", icon: PlusCircle },
  { to: "/experiments", label: "Experiments", icon: FlaskConical },
  { to: "/reports", label: "Reports & RCA", icon: FileText },
  { to: "/infrastructure", label: "Infrastructure", icon: Server },
  { to: "/settings", label: "Settings", icon: Settings },
];

export function Sidebar({ open, onClose }: { open: boolean; onClose: () => void }) {
  return (
    <>
      <div
        className={cn("fixed inset-0 z-30 bg-black/50 lg:hidden", open ? "block" : "hidden")}
        onClick={onClose}
        aria-hidden
      />
      <aside
        className={cn(
          "fixed inset-y-0 left-0 z-40 flex w-60 flex-col border-r border-line bg-panel transition-transform lg:translate-x-0",
          open ? "translate-x-0" : "-translate-x-full",
        )}
      >
        <div className="flex h-14 items-center justify-between border-b border-line px-4">
          <div className="flex items-center gap-2.5">
            <div className="flex size-7 items-center justify-center rounded-md border border-accent/30 bg-accent-soft">
              <Activity className="size-4 text-accent" aria-hidden />
            </div>
            <div className="leading-tight">
              <div className="text-sm font-semibold text-ink">{PRODUCT_NAME}</div>
              <div className="text-[11px] text-ink-3">Resilience testing</div>
            </div>
          </div>
          <button className="text-ink-3 hover:text-ink lg:hidden" onClick={onClose} aria-label="Close menu">
            <X className="size-4" />
          </button>
        </div>
        <nav className="flex-1 space-y-0.5 overflow-y-auto p-2.5" aria-label="Main">
          {NAV.map(({ to, label, icon: Icon, end }) => (
            <NavLink
              key={to}
              to={to}
              end={end}
              onClick={onClose}
              className={({ isActive }) =>
                cn(
                  "flex items-center gap-2.5 rounded-md px-2.5 py-2 text-[13px] transition-colors",
                  isActive
                    ? "bg-panel-3 font-medium text-ink shadow-[inset_2px_0_0_var(--color-accent)]"
                    : "text-ink-2 hover:bg-panel-2 hover:text-ink",
                )
              }
            >
              <Icon className="size-4 shrink-0" aria-hidden />
              {label}
            </NavLink>
          ))}
        </nav>
        <div className="border-t border-line px-4 py-3 text-[11px] leading-relaxed text-ink-3">
          Local control plane · Docker Compose + Toxiproxy
        </div>
      </aside>
    </>
  );
}
