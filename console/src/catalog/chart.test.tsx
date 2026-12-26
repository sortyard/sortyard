import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, beforeAll, expect, test } from "vitest";
import { CATALOG_ID } from "./registry";
import { Surfaces } from "./Surfaces";

// The chart is its own lazy chunk (chart.tsx). Its first import reads and transforms the whole chart
// library, which on a cold, busy runner takes longer than waitFor's one second. It is loaded here,
// so each test's wait is for the chart to be drawn, never for the library to be read from disk.
beforeAll(() => import("./ChartView"));

afterEach(cleanup);

const V = "1.0";
const rows = [
  { day: "Mon", n: 3 },
  { day: "Tue", n: 5 },
  { day: "Wed", n: 2 },
];
const surface = (kind: string, data: unknown) => [
  { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
  {
    version: V,
    updateComponents: {
      surfaceId: "s",
      components: [{ id: "root", component: "Chart", kind, data: { "@path": "/rows" }, x: "day", y: "n", label: "<b>Runs</b>" }],
    },
  },
  { version: V, updateDataModel: { surfaceId: "s", path: "/", value: { rows: data } } },
];

test.each(["bar", "line", "area"])("a bound list renders as %s", async (kind) => {
  const { container } = render(<Surfaces messages={surface(kind, rows)} />);
  await waitFor(() => expect(container.querySelector(".recharts-responsive-container")).not.toBeNull());
  await waitFor(() => expect(container.querySelector(kind === "bar" ? ".recharts-bar" : kind === "line" ? ".recharts-line" : ".recharts-area")).not.toBeNull());
  expect(container.textContent).toContain("<b>Runs</b>");
  expect(container.querySelector("b")).toBeNull();
  expect(container.textContent).not.toContain("No data");
});

test.each([[[]], [undefined], ["text"], [[{ day: "Mon", n: "x" }]]])("an unusable list (%j) shows the empty state", async (data) => {
  const { container } = render(<Surfaces messages={surface("bar", data)} />);
  await waitFor(() => expect(container.textContent).toContain("No data"));
  expect(container.querySelector(".recharts-wrapper")).toBeNull();
});

test("the categories on the axis are text nodes, drawn as written", async () => {
  const hostile = [
    { day: "<img src=x onerror=alert(1)>", n: 3 },
    { day: "**bold**", n: 1 },
  ];
  const { container } = render(<Surfaces messages={surface("bar", hostile)} />);
  await waitFor(() => expect(container.querySelector(".recharts-bar")).not.toBeNull());
  await waitFor(() => expect(container.querySelector(".recharts-xAxis-tick-labels")?.textContent).toContain("<img src=x onerror=alert(1)>"));
  expect(container.querySelector(".recharts-xAxis-tick-labels")?.textContent).toContain("**bold**");
  expect(container.querySelector("img")).toBeNull();
});

test("a chart in a Row keeps a width of its own", async () => {
  const messages = [
    { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
    {
      version: V,
      updateComponents: {
        surfaceId: "s",
        components: [
          { id: "root", component: "Row", children: ["c"] },
          { id: "c", component: "Chart", kind: "bar", data: { "@path": "/rows" }, x: "day", y: "n" },
        ],
      },
    },
    { version: V, updateDataModel: { surfaceId: "s", path: "/", value: { rows } } },
  ];
  const { container } = render(<Surfaces messages={messages} />);
  await waitFor(() => expect(container.querySelector(".recharts-bar")).not.toBeNull());
  const figure = container.querySelector("figure");
  // It grows into the line's free space with a floor, but never claims the whole line (w-full),
  // which would stop two charts in a wrapping Row from sharing it.
  expect(figure?.className).toMatch(/\bflex-1\b/);
  expect(figure?.className).toMatch(/\bmin-w-/);
  expect(figure?.className).not.toMatch(/\bw-full\b/);
});

test("recharts never measures a model string in a span of its own", async () => {
  // recharts sizes text by writing it into an offscreen span on document.body; record every
  // string written there while the chart renders.
  const written: string[] = [];
  const observer = new MutationObserver((records) => {
    for (const r of records) {
      const el = r.target instanceof Element ? r.target : r.target.parentElement;
      if (el?.id === "recharts_measurement_span") written.push(el.textContent ?? "");
      for (const n of r.addedNodes) if (n instanceof Element && n.id === "recharts_measurement_span") written.push(n.textContent ?? "");
    }
  });
  observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  const hostile = [
    { day: "<img src=x onerror=alert(1)>", n: 3 },
    { day: "**bold**", n: 1 },
  ];
  const { container } = render(<Surfaces messages={surface("bar", hostile)} />);
  await waitFor(() => expect(container.querySelector(".recharts-xAxis-tick-labels")?.textContent).toContain("**bold**"));
  written.push(document.getElementById("recharts_measurement_span")?.textContent ?? "");
  observer.disconnect();
  for (const w of written) {
    expect(w).not.toContain("onerror");
    expect(w).not.toContain("**bold**");
  }
});

test("a list longer than the cap says the plot shows only the first points", async () => {
  const many = Array.from({ length: 501 }, (_, i) => ({ day: `d${i}`, n: i }));
  const { container } = render(<Surfaces messages={surface("line", many)} />);
  await waitFor(() => expect(container.querySelector(".recharts-line")).not.toBeNull());
  expect(container.textContent).toContain("Showing the first 500 of 501 points");
});

test("a list within the cap has no such notice", async () => {
  const { container } = render(<Surfaces messages={surface("line", rows)} />);
  await waitFor(() => expect(container.querySelector(".recharts-line")).not.toBeNull());
  expect(container.textContent).not.toContain("Showing the first");
});

test.each(["line", "area"])("a %s chart's end ticks read inward from the plot's edges", async (kind) => {
  const days = [{ day: "Monday", n: 1 }, { day: "Tuesday", n: 2 }, { day: "Wednesday", n: 3 }];
  const { container } = render(<Surfaces messages={surface(kind, days)} />);
  await waitFor(() => expect(container.querySelector(".recharts-xAxis-tick-labels")?.textContent).toContain("Wednesday"));
  const anchors = [...container.querySelectorAll(".recharts-xAxis-tick-labels text")].map((t) => [t.textContent, t.getAttribute("text-anchor")]);
  expect(anchors).toEqual([["Monday", "start"], ["Tuesday", "middle"], ["Wednesday", "end"]]);
});

test("a bar chart's ticks stay centered on their bars", async () => {
  const { container } = render(<Surfaces messages={surface("bar", rows)} />);
  await waitFor(() => expect(container.querySelector(".recharts-xAxis-tick-labels")?.textContent).toContain("Wed"));
  const anchors = [...container.querySelectorAll(".recharts-xAxis-tick-labels text")].map((t) => t.getAttribute("text-anchor"));
  expect(anchors).toEqual(["middle", "middle", "middle"]);
});

test.each([["request-count"], ["réussites"]])("a field named %s is plotted", async (field) => {
  const messages = [
    { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
    {
      version: V,
      updateComponents: {
        surfaceId: "s",
        components: [{ id: "root", component: "Chart", kind: "bar", data: { "@path": "/rows" }, x: "day", y: field }],
      },
    },
    { version: V, updateDataModel: { surfaceId: "s", path: "/", value: { rows: [{ day: "Mon", [field]: 3 }] } } },
  ];
  const { container } = render(<Surfaces messages={messages} />);
  await waitFor(() => expect(container.querySelector(".recharts-bar")).not.toBeNull());
  expect(container.textContent).not.toContain("No data");
});
