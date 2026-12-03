// The chart itself: shadcn chart (components/ui/chart.tsx) over recharts. Only chart.tsx imports
// this, lazily, so the library is its own chunk and stays out of the initial load (400 KiB budget,
// tests/test_console_bundle.py). Every model-written string drawn here (the categories on the x
// axis and in the tooltip, the series label) is rendered through catalog/text.tsx as a React text
// node: the axis ticks and the tooltip are our own renderers, never recharts' default ones.
import { Area, AreaChart, Bar, BarChart, CartesianGrid, Line, LineChart, XAxis, YAxis } from "recharts";
import { ChartContainer, ChartTooltip, ChartTooltipContent, type ChartConfig } from "../components/ui/chart";
import { InertText, literal } from "./text";

export interface Point {
  x: string | number;
  y: number;
}

const COLOR = "#0369a1";
const FILL = "var(--color-y)";

/** An axis tick: the value as a text node inside the SVG <text> recharts positions. */
function Tick({ x, y, payload, textAnchor, dy }: { x?: number; y?: number; payload?: { value?: unknown }; textAnchor?: "start" | "middle" | "end"; dy?: number }) {
  return (
    <text x={x} y={y} dy={dy} textAnchor={textAnchor} fontSize={12} fill="#64748b">
      <InertText value={payload?.value} />
    </text>
  );
}

const text = (v: unknown) => <InertText value={v} />;

export default function ChartView({ kind, points, label, field }: { kind: "bar" | "line" | "area"; points: Point[]; label?: unknown; field?: unknown }) {
  // The series' name: the Text label, else the y field's name; either is a text node.
  const config: ChartConfig = { y: { label: text(literal(label) !== "" ? label : field), color: COLOR } };
  const common = { data: points, margin: { top: 8, right: 8, bottom: 0, left: 0 }, accessibilityLayer: true };
  const axes = (
    <>
      <CartesianGrid strokeDasharray="3 3" vertical={false} />
      <XAxis dataKey="x" tickLine={false} axisLine={false} tick={<Tick dy={12} textAnchor="middle" />} />
      <YAxis tickLine={false} axisLine={false} width={40} tick={<Tick dy={4} textAnchor="end" />} />
      <ChartTooltip content={<ChartTooltipContent labelFormatter={text} valueFormatter={text} />} />
    </>
  );
  return (
    <ChartContainer config={config}>
      {kind === "bar" ? (
        <BarChart {...common}>
          {axes}
          <Bar dataKey="y" fill={FILL} radius={[3, 3, 0, 0]} isAnimationActive={false} />
        </BarChart>
      ) : kind === "area" ? (
        <AreaChart {...common}>
          {axes}
          <Area dataKey="y" type="monotone" stroke={FILL} fill={FILL} fillOpacity={0.2} isAnimationActive={false} />
        </AreaChart>
      ) : (
        <LineChart {...common}>
          {axes}
          <Line dataKey="y" type="monotone" stroke={FILL} strokeWidth={2} dot={false} isAnimationActive={false} />
        </LineChart>
      )}
    </ChartContainer>
  );
}
