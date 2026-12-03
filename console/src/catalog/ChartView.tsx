// The chart itself (recharts, shadcn chart's library). Only chart.tsx imports this, lazily, so the
// library is its own chunk and stays out of the initial load (400 KiB budget, tests/test_console_bundle.py).
// Nothing model-written goes in as a recharts prop: the series label and axis label are rendered by
// the caller as text nodes; the only strings here are field values drawn as SVG text.
import { Area, AreaChart, Bar, BarChart, CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

export interface Point {
  x: string | number;
  y: number;
}

const COLOR = "#0369a1";

export default function ChartView({ kind, points }: { kind: "bar" | "line" | "area"; points: Point[] }) {
  const common = { data: points, margin: { top: 8, right: 8, bottom: 0, left: 0 } };
  const axes = (
    <>
      <CartesianGrid strokeDasharray="3 3" vertical={false} />
      <XAxis dataKey="x" tickLine={false} axisLine={false} fontSize={12} />
      <YAxis tickLine={false} axisLine={false} fontSize={12} width={40} />
      <Tooltip />
    </>
  );
  return (
    <ResponsiveContainer width="100%" height={240} initialDimension={{ width: 600, height: 240 }}>
      {kind === "bar" ? (
        <BarChart {...common}>
          {axes}
          <Bar dataKey="y" fill={COLOR} radius={[3, 3, 0, 0]} isAnimationActive={false} />
        </BarChart>
      ) : kind === "area" ? (
        <AreaChart {...common}>
          {axes}
          <Area dataKey="y" type="monotone" stroke={COLOR} fill={COLOR} fillOpacity={0.2} isAnimationActive={false} />
        </AreaChart>
      ) : (
        <LineChart {...common}>
          {axes}
          <Line dataKey="y" type="monotone" stroke={COLOR} strokeWidth={2} dot={false} isAnimationActive={false} />
        </LineChart>
      )}
    </ResponsiveContainer>
  );
}
