// The Chart component's body: rows from the bound list, the series label as Text, an empty state,
// and the chart library loaded as its own lazy chunk (ChartView).
import { Suspense, lazy } from "react";
import { InertText, literal } from "./text";
import type { Point } from "./ChartView";

const ChartView = lazy(() => import("./ChartView"));

const MAX_POINTS = 500;

/** The plottable points of a resolved list: x a string or number, y a finite number; others dropped. */
export function toPoints(data: unknown, x: unknown, y: unknown): Point[] {
  if (!Array.isArray(data) || typeof x !== "string" || typeof y !== "string") return [];
  const out: Point[] = [];
  for (const row of data) {
    if (typeof row !== "object" || row === null || Array.isArray(row)) continue;
    const xv = Object.hasOwn(row, x) ? (row as Record<string, unknown>)[x] : undefined;
    const yv = Object.hasOwn(row, y) ? (row as Record<string, unknown>)[y] : undefined;
    if ((typeof xv === "string" || typeof xv === "number") && typeof yv === "number" && Number.isFinite(yv)) {
      out.push({ x: xv, y: yv });
      if (out.length >= MAX_POINTS) break;
    }
  }
  return out;
}

export function ChartBody({ kind, data, x, y, label, xLabel }: Record<string, unknown>) {
  const points = toPoints(data, x, y);
  const k = kind === "line" || kind === "area" ? kind : "bar";
  return (
    <figure className="flex flex-col gap-1">
      {literal(label) !== "" ? (
        <figcaption className="break-words text-xs text-slate-600">
          <InertText value={label} />
        </figcaption>
      ) : null}
      {points.length === 0 ? (
        <p className="text-sm text-slate-500">No data</p>
      ) : (
        <Suspense fallback={<div className="h-60" />}>
          <ChartView kind={k} points={points} />
        </Suspense>
      )}
      {literal(xLabel) !== "" ? (
        <span className="break-words text-center text-xs text-slate-500">
          <InertText value={xLabel} />
        </span>
      ) : null}
    </figure>
  );
}
