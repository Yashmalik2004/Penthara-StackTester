import type { ReactNode } from "react";

export function TooltipBox({ title, rows }: { title: ReactNode; rows: [ReactNode, ReactNode][] }) {
  return (
    <div className="rounded-md border border-line-strong bg-panel-2 px-3 py-2 text-xs shadow-xl">
      <div className="mb-1 font-medium text-ink">{title}</div>
      {rows.map(([k, v], i) => (
        <div key={i} className="flex justify-between gap-4 text-ink-2">
          <span>{k}</span>
          <span className="tabular-nums text-ink">{v}</span>
        </div>
      ))}
    </div>
  );
}
