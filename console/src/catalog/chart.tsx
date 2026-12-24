// The Chart component's body: rows from the bound list, the series label as Text, an empty state,
// and the chart library loaded as its own lazy chunk (ChartView).
import { Component, Suspense, lazy, type ReactNode } from "react";
import { InertText, literal } from "./text";
import type { Point } from "./ChartView";

const ChartView = lazy(() => import("./ChartView"));

const MAX_POINTS = 500;

/** A chart chunk that fails to load (a network error, a redeploy) shows a notice in the chart's
 * place; without this the rejected import would unmount the whole surface, siblings included. */
class ChartLoadBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? <p className="text-sm text-slate-500 dark:text-slate-400">Chart unavailable</p> : this.props.children;
  }
}

/** The plottable points of a resolved list: x a string or number, y a finite number; others dropped.
 * At most MAX_POINTS are kept; `total` counts every plottable row so a cut can be shown. */
export function toPoints(data: unknown, x: unknown, y: unknown): { points: Point[]; total: number } {
  if (!Array.isArray(data) || typeof x !== "string" || typeof y !== "string") return { points: [], total: 0 };
  let total = 0;
  const out: Point[] = [];
  for (const row of data) {
    if (typeof row !== "object" || row === null || Array.isArray(row)) continue;
    const xv = Object.hasOwn(row, x) ? (row as Record<string, unknown>)[x] : undefined;
    const yv = Object.hasOwn(row, y) ? (row as Record<string, unknown>)[y] : undefined;
    if ((typeof xv === "string" || typeof xv === "number") && typeof yv === "number" && Number.isFinite(yv)) {
      total += 1;
      if (out.length < MAX_POINTS) out.push({ x: xv, y: yv });
    }
  }
  return { points: out, total };
}

export function ChartBody({ kind, data, x, y, label, xLabel, empty = "No data" }: Record<string, unknown> & { empty?: ReactNode }) {
  const { points, total } = toPoints(data, x, y);
  const k = kind === "line" || kind === "area" ? kind : "bar";
  return (
    // flex-1 with a floor: in a Row the figure has no intrinsic width of its own (the chart sizes to
    // its container), so it grows into the space the line leaves and wraps only below min-w-64;
    // charts that fit side by side share a line. In a Column or a Card it is full width as a block.
    <figure className="flex min-w-64 flex-1 flex-col gap-1">
      {literal(label) !== "" ? (
        <figcaption className="break-words text-xs text-slate-600 dark:text-slate-300">
          <InertText value={label} />
        </figcaption>
      ) : null}
      {points.length === 0 ? (
        <p className="text-sm text-slate-500 dark:text-slate-400">{empty}</p>
      ) : (
        <ChartLoadBoundary>
          <Suspense fallback={<div className="h-60" />}>
            <ChartView kind={k} points={points} label={label} />
          </Suspense>
        </ChartLoadBoundary>
      )}
      {total > points.length ? (
        <p className="text-xs text-slate-500 dark:text-slate-400">
          Showing the first {points.length} of {total} points
        </p>
      ) : null}
      {literal(xLabel) !== "" ? (
        <span className="break-words text-center text-xs text-slate-500 dark:text-slate-400">
          <InertText value={xLabel} />
        </span>
      ) : null}
    </figure>
  );
}
