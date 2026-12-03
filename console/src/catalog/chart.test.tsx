import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { CATALOG_ID } from "./registry";
import { Surfaces } from "./Surfaces";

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
  expect(figure?.className).toMatch(/\bw-full\b/);
  expect(figure?.className).toMatch(/\bmin-w-/);
});
