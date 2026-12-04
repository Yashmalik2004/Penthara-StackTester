import type { ReactNode } from "react";
import { Card } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/feedback";

export function StatTile({
  label, value, unit, sub, icon, loading,
}: { label: string; value: ReactNode; unit?: string; sub?: ReactNode; icon?: ReactNode; loading?: boolean }) {
  return (
    <Card className="px-4 py-3.5">
      <div className="flex items-center justify-between">
        <span className="text-xs font-medium text-ink-3">{label}</span>
        {icon ? <span className="text-ink-3">{icon}</span> : null}
      </div>
      {loading ? (
        <Skeleton className="mt-2.5 h-7 w-20" />
      ) : (
        <div className="mt-1.5 flex items-baseline gap-1">
          <span className="text-[26px] font-semibold leading-8 tracking-tight text-ink tabular-nums">{value}</span>
          {unit ? <span className="text-sm text-ink-3">{unit}</span> : null}
        </div>
      )}
      {sub ? <div className="mt-1 text-xs text-ink-3">{sub}</div> : null}
    </Card>
  );
}
