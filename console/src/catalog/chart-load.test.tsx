// A chart chunk that fails to load leaves the rest of the surface standing.
import { cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { CATALOG_ID } from "./registry";
import { Surfaces } from "./Surfaces";

vi.mock("./ChartView", () => {
  throw new Error("chunk failed to load");
});

afterEach(cleanup);

test("a failed chart import shows a notice and keeps its siblings", async () => {
  const V = "1.0";
  const messages = [
    { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
    {
      version: V,
      updateComponents: {
        surfaceId: "s",
        components: [
          { id: "root", component: "Column", children: ["c", "t"] },
          { id: "c", component: "Chart", kind: "bar", data: { "@path": "/rows" }, x: "day", y: "n" },
          { id: "t", component: "Text", text: "sibling stays" },
        ],
      },
    },
    { version: V, updateDataModel: { surfaceId: "s", path: "/", value: { rows: [{ day: "Mon", n: 1 }] } } },
  ];
  const { container } = render(<Surfaces messages={messages} />);
  await waitFor(() => expect(container.textContent).toContain("Chart unavailable"));
  expect(container.textContent).toContain("sibling stays");
});
