// shadcn/ui Chart (https://ui.shadcn.com/docs/components/chart): ChartContainer, ChartTooltip and
// ChartTooltipContent over recharts, with a ChartConfig naming each series' label and colour.
// Two departures from the upstream file (SY-DEC-023): the colours go in as CSS variables on the
// container's style, not a <style> element written as raw HTML; and every label is
// a ReactNode the caller supplies, so model-written text reaches the page only as the caller renders
// it (catalog/text.tsx). Only catalog/ChartView.tsx imports this, so it rides in the lazy chunk.
import { createContext, useContext, type CSSProperties, type ComponentProps, type ReactNode } from "react";
import { ResponsiveContainer, Tooltip } from "recharts";
import { cn } from "../../lib";

export type ChartConfig = Record<string, { label?: ReactNode; color?: string }>;

const ChartContext = createContext<ChartConfig | null>(null);

function useChart(): ChartConfig {
  const config = useContext(ChartContext);
  if (config === null) throw new Error("useChart must be used within a <ChartContainer />");
  return config;
}

export function ChartContainer({
  config,
  className,
  children,
  style,
  height = 240,
  ...props
}: Omit<ComponentProps<"div">, "children"> & {
  config: ChartConfig;
  height?: number;
  children: ComponentProps<typeof ResponsiveContainer>["children"];
}) {
  const vars: Record<string, string> = {};
  for (const [key, item] of Object.entries(config)) {
    if (item.color !== undefined && /^[A-Za-z0-9_-]+$/.test(key)) vars[`--color-${key}`] = item.color;
  }
  return (
    <ChartContext.Provider value={config}>
      <div
        data-slot="chart"
        className={cn("w-full text-xs [&_.recharts-cartesian-grid_line]:stroke-slate-200 dark:[&_.recharts-cartesian-grid_line]:stroke-slate-700", className)}
        style={{ ...vars, ...style } as CSSProperties}
        {...props}
      >
        <ResponsiveContainer width="100%" height={height} initialDimension={{ width: 600, height }}>
          {children}
        </ResponsiveContainer>
      </div>
    </ChartContext.Provider>
  );
}

export const ChartTooltip = Tooltip;

type TooltipItem = { dataKey?: unknown; name?: unknown; value?: unknown; color?: string };

export function ChartTooltipContent({
  active,
  payload,
  label,
  labelFormatter,
  valueFormatter,
  className,
}: {
  active?: boolean;
  payload?: readonly TooltipItem[];
  label?: unknown;
  /** The category (x) shown as the tooltip's title. */
  labelFormatter: (label: unknown) => ReactNode;
  /** A series value. */
  valueFormatter: (value: unknown) => ReactNode;
  className?: string;
}) {
  const config = useChart();
  if (!active || !payload || payload.length === 0) return null;
  return (
    <div className={cn("grid min-w-32 gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs shadow-md", className)}>
      <div className="font-medium text-slate-900">{labelFormatter(label)}</div>
      {payload.map((item, i) => {
        const key = typeof item.dataKey === "string" ? item.dataKey : "";
        const entry = Object.hasOwn(config, key) ? config[key] : undefined;
        return (
          <div key={i} className="flex items-center gap-2">
            <span
              className="h-2.5 w-2.5 shrink-0 rounded-[2px]"
              style={{ background: entry?.color ?? item.color }}
              aria-hidden="true"
            />
            <span className="flex-1 text-slate-500 dark:text-slate-400">{entry?.label ?? null}</span>
            <span className="font-mono font-medium tabular-nums text-slate-900">{valueFormatter(item.value)}</span>
          </div>
        );
      })}
    </div>
  );
}
