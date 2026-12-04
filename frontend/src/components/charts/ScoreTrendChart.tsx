import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import type { DashboardSummary } from "@/lib/types";
import { fmtScore, fmtTime, humanize } from "@/lib/format";
import { chart } from "./theme";
import { TooltipBox } from "./ChartTooltip";

type Point = DashboardSummary["trend"][number];

export function ScoreTrendChart({ data }: { data: Point[] }) {
  const rows = data.map((d, i) => ({ ...d, idx: i + 1 }));
  return (
    <div className="h-64 w-full" role="img" aria-label="Resilience score per experiment over time">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={rows} margin={{ top: 12, right: 92, bottom: 4, left: -12 }}>
          <CartesianGrid stroke={chart.grid} vertical={false} />
          <XAxis
            dataKey="idx"
            tick={{ fill: chart.axis, fontSize: 11 }}
            tickLine={false}
            axisLine={{ stroke: chart.grid }}
            tickFormatter={(i: number) => `#${i}`}
            interval="preserveStartEnd"
          />
          <YAxis
            domain={[0, 100]}
            ticks={[0, 25, 50, 75, 100]}
            tick={{ fill: chart.axis, fontSize: 11 }}
            tickLine={false}
            axisLine={false}
          />
          <ReferenceLine
            y={85}
            stroke={chart.good}
            strokeDasharray="4 4"
            strokeOpacity={0.6}
            label={{ value: "Resilient ≥ 85", position: "right", fill: chart.ink2, fontSize: 11 }}
          />
          <ReferenceLine
            y={60}
            stroke={chart.warn}
            strokeDasharray="4 4"
            strokeOpacity={0.6}
            label={{ value: "Partial ≥ 60", position: "right", fill: chart.ink2, fontSize: 11 }}
          />
          <Tooltip
            cursor={{ stroke: chart.axis, strokeDasharray: "3 3" }}
            content={({ active, payload }) => {
              if (!active || !payload?.length) return null;
              const p = payload[0].payload as Point & { idx: number };
              return (
                <TooltipBox
                  title={p.experiment_id}
                  rows={[
                    ["Score", fmtScore(p.score)],
                    ["Classification", humanize(p.classification)],
                    ["Target / fault", `${p.target_service} · ${p.fault_type}`],
                    ["Executed", fmtTime(p.timestamp)],
                  ]}
                />
              );
            }}
          />
          <Line
            type="linear"
            dataKey="score"
            stroke={chart.series}
            strokeWidth={2}
            dot={{ r: 4, fill: chart.series, stroke: chart.surface, strokeWidth: 2 }}
            activeDot={{ r: 6, fill: chart.series, stroke: chart.surface, strokeWidth: 2 }}
            isAnimationActive={false}
          />
        </LineChart>
      </ResponsiveContainer>
    </div>
  );
}
