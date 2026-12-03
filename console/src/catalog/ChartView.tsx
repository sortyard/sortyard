// The chart itself: shadcn chart (components/ui/chart.tsx) over recharts. Only chart.tsx imports
// this, lazily, so the library is its own chunk and stays out of the initial load (400 KiB budget,
// tests/test_console_bundle.py). Every model-written string drawn here (the categories on the x
// axis and in the tooltip, the series label) is rendered through catalog/text.tsx as a React text
// node: the axis ticks and the tooltip are our own renderers, never recharts' default ones. The
// axes take a numeric tick interval: with any other interval recharts measures each tick's string
// by writing it into an offscreen span on document.body, outside text.tsx.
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

/** At most this many x ticks are drawn; the interval is computed here, never measured by recharts. */
const MAX_TICKS = 8;

export default function ChartView({ kind, points, label }: { kind: "bar" | "line" | "area"; points: Point[]; label?: unknown }) {
  // The series' name: the Text label as a text node, else none (the y field selector is never shown).
  const config: ChartConfig = { y: { label: literal(label) !== "" ? text(label) : undefined, color: COLOR } };
  const xInterval = Math.max(0, Math.ceil(points.length / MAX_TICKS) - 1);
  const common = { data: points, margin: { top: 8, right: 8, bottom: 0, left: 0 }, accessibilityLayer: true };
  const axes = (
    <>
      <CartesianGrid strokeDasharray="3 3" vertical={false} />
      <XAxis dataKey="x" interval={xInterval} tickLine={false} axisLine={false} tick={<Tick dy={12} textAnchor="middle" />} />
      <YAxis interval={0} tickLine={false} axisLine={false} width={40} tick={<Tick dy={4} textAnchor="end" />} />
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
