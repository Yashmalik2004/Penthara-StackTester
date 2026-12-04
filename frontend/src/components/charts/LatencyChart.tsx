import { Bar, BarChart, CartesianGrid, LabelList, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { ExperimentMetrics } from "@/lib/types";
import { fmtMs, fmtPct } from "@/lib/format";
import { chart } from "./theme";
import { TooltipBox } from "./ChartTooltip";

const STAGES = [
  ["baseline", "Baseline"],
  ["during_fault", "During fault"],
  ["recovery", "Recovery"],
] as const;

/** Average client-side latency per stage (values from stacktester/metrics.py). */
export function LatencyChart({ metrics }: { metrics: ExperimentMetrics }) {
  const data = STAGES.map(([key, label]) => {
    const s = metrics[key];
    return {
      label,
      avg: s.average_latency_ms,
      p95: s.p95_latency_ms,
      max: s.max_latency_ms,
      app: s.average_app_latency_ms,
      success: s.success_rate,
      n: s.latency_samples,
    };
  });
  return (
    <div className="h-72 w-full" role="img" aria-label="Average client latency by experiment stage">
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 22, right: 8, bottom: 0, left: -6 }} barCategoryGap="32%">
          <CartesianGrid stroke={chart.grid} vertical={false} />
          <XAxis dataKey="label" tick={{ fill: chart.ink2, fontSize: 12 }} tickLine={false} axisLine={{ stroke: chart.grid }} />
          <YAxis
            tick={{ fill: chart.axis, fontSize: 11 }}
            tickLine={false}
            axisLine={false}
            tickFormatter={(v: number) => `${v} ms`}
            width={64}
          />
          <Tooltip
            cursor={{ fill: "#ffffff08" }}
            content={({ active, payload }) => {
              if (!active || !payload?.length) return null;
              const p = payload[0].payload as (typeof data)[number];
              return (
                <TooltipBox
                  title={p.label}
                  rows={[
                    ["Average (client)", fmtMs(p.avg)],
                    ["P95 (client)", fmtMs(p.p95)],
                    ["Max (client)", fmtMs(p.max)],
                    ["Average (application)", fmtMs(p.app)],
                    ["Success rate", fmtPct(p.success)],
                    ["Latency samples", String(p.n)],
                  ]}
                />
              );
            }}
          />
          <Bar dataKey="avg" fill={chart.series} radius={[4, 4, 0, 0]} maxBarSize={72} isAnimationActive={false}>
            <LabelList
              dataKey="avg"
              content={(props) => {
                const { x, y, width, value } = props as { x?: number | string; y?: number | string; width?: number | string; value?: unknown };
                const cx = Number(x ?? 0) + Number(width ?? 0) / 2;
                return (
                  <text x={cx} y={Number(y ?? 0) - 6} textAnchor="middle" fill={chart.ink} fontSize={12}>
                    {typeof value === "number" ? `${value.toFixed(1)} ms` : "n/a"}
                  </text>
                );
              }}
            />
          </Bar>
        </BarChart>
      </ResponsiveContainer>
    </div>
  );
}
