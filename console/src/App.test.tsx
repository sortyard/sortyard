// A person who opens the console with All projects chosen can press any menu entry and get somewhere.
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "./App";
import ITEM from "../../src/sortyard/console/views/item.json";
import ITEM_DECISIONS from "../../src/sortyard/console/views/item-decisions.json";
import RUNS from "../../src/sortyard/console/views/runs.json";

// A view of one item beside its project's runs, as a workspace may save.
const ITEM_PROJECT = {
  id: "item-project",
  title: "Item in project",
  spec: {
    route: "/items/{item_id}/projects/{project_id}",
    a2ui: [
      { version: "1.0", createSurface: { surfaceId: "s", catalogId: "https://sortyard.ai/spec/console-catalog.schema.json" } },
      {
        version: "1.0",
        updateComponents: {
          surfaceId: "s",
          components: [
            { id: "root", component: "Column", children: ["title", "runs"] },
            { id: "title", component: "Heading", text: { "@path": "/item/title" }, level: 1 },
            {
              id: "runs",
              component: "Table",
              rows: { "@path": "/runs/items" },
              columns: [{ key: "item_id", header: "Item", kind: "link" }],
              route: "/items/{item_id}",
              linkFields: [{ name: "item_id", field: "item_id" }],
              empty: "No runs",
            },
          ],
        },
      },
    ],
    bindings: [
      { path: "/item", operation: "getItem", params: { item_id: "{item_id}" } },
      { path: "/runs", operation: "listRuns", params: { project_id: "{project_id}" } },
    ],
  },
};

const VIEWS = [ITEM, ITEM_DECISIONS, RUNS, ITEM_PROJECT].map((v) => ({ ...v, builtin: true, route: v.spec.route }));
const RUN = { id: "run-1", item_id: "item-of-p2", project_id: "p2", stage: "build", state: "running" };
// Only item-x exists: a read of any other item is a 404.
const ITEM_X: Record<string, unknown> = {
  "/items/item-x": { id: "item-x", project_id: "p2", title: "Ship the chain view", state: "fixing", owner: "executor", reason: "fix-in-progress", repository: "sortyard/sortyard", blocked_by: [], blocks: [] },
  "/items/item-x/runs": { items: [], next_cursor: null },
  "/items/item-x/findings": { item_id: "item-x", open: 0, rounds: [] },
  "/eval-runs?subject_ref=item-x": { items: [], next_cursor: null },
  "/decisions?task_id=item-x": {
    items: [{ id: "dec-1", state: "open", question: "Which engine for item-x?", task_id: "item-x", item_id: "item-x", about: "item-x" }],
    next_cursor: null,
  },
};

beforeEach(() => {
  sessionStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
  history.replaceState(null, "", "/console/");
  vi.stubGlobal("fetch", async (url: string) => {
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", project_id: null, expires_at: "x" });
    const path = url.replace("/v1/workspaces/ws-1", "");
    if (path === "/views") return Response.json({ items: VIEWS });
    const view = VIEWS.find((v) => path === `/views/${v.id}`);
    if (view) return Response.json(view);
    if (path === "/item-projects") return Response.json({ items: ["p1", "p2"].map((project_id) => ({ project_id, counts: {} })) });
    if (Object.hasOwn(ITEM_X, path)) return Response.json(ITEM_X[path]);
    if (/[/=]p2\b/.test(path)) return Response.json({ items: [RUN], next_cursor: null });
    return new Response("{}", { status: 404 });
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

const menu = () => screen.findByRole("navigation", { name: "Main" });

test("CASE 1: with All projects, Runs offers the projects; choosing one shows its runs and selects it at the top", async () => {
  render(<App />);
  const top = (await screen.findByLabelText("Project")) as HTMLSelectElement;
  expect(top.value).toBe("");
  fireEvent.click(await within(await menu()).findByRole("button", { name: "Runs" }));
  expect(await screen.findByText("Choose a project to see this.")).toBeTruthy();
  const page = within(screen.getByRole("main"));
  expect(page.getByRole("heading", { name: "Runs" })).toBeTruthy();
  expect(await page.findByRole("button", { name: "p1" })).toBeTruthy();
  fireEvent.click(page.getByRole("button", { name: "p2" }));
  expect((await page.findAllByRole("link", { name: "item-of-p2" })).length).toBeGreaterThan(0);
  expect(top.value).toBe("p2");
  expect(screen.queryByText("Choose a project to see this.")).toBeNull();
  expect(window.location.pathname).toBe("/console/v/runs/p2");
});

test("CASE 2: Item and Item decisions are not in the menu; an item's address still opens it", async () => {
  history.replaceState(null, "", "/console/items/item-x");
  render(<App />);
  const nav = within(await menu());
  await nav.findByRole("button", { name: "Runs" });
  expect(nav.queryByRole("button", { name: "Item" })).toBeNull();
  expect(nav.queryByRole("button", { name: "Item decisions" })).toBeNull();
  // The address shows the item itself.
  const page = within(screen.getByRole("main"));
  expect(await page.findByRole("heading", { name: "Ship the chain view" })).toBeTruthy();
  expect(page.getByText("item-x")).toBeTruthy();
  expect(page.getByText("fixing")).toBeTruthy();
  // The item's decisions are reached from the item.
  fireEvent.click(page.getByRole("button", { name: "Item decisions" }));
  expect(await page.findByRole("heading", { name: "Decisions about this item" })).toBeTruthy();
  expect(await page.findByText("Which engine for item-x?")).toBeTruthy();
  expect(window.location.pathname).toBe("/console/v/item-decisions/item-x");
});

// A saved view that needs an item and a project: its address gives the item, the person the project.
test.each([
  ["a button on the page", "/console/v/item-project/item-x", () => fireEvent.click(within(screen.getByRole("main")).getByRole("button", { name: "p2" }))],
  ["the picker at the top", "/console/v/item-project/item-x", () => fireEvent.change(screen.getByLabelText("Project"), { target: { value: "p2" } })],
  ["a button, from a link's address", "/console/#/v/item-project/item-x", () => fireEvent.click(within(screen.getByRole("main")).getByRole("button", { name: "p2" }))],
])("CASE 1: choosing a project keeps the item the address names: %s", async (_how, address, choose) => {
  history.replaceState(null, "", address);
  render(<App />);
  const page = within(await screen.findByRole("main"));
  expect(await page.findByText("Choose a project to see this.")).toBeTruthy();
  await page.findByRole("button", { name: "p2" });
  choose();
  expect(await page.findByRole("heading", { name: "Ship the chain view" })).toBeTruthy();
  expect((await page.findAllByRole("link", { name: "item-of-p2" })).length).toBeGreaterThan(0);
  expect((screen.getByLabelText("Project") as HTMLSelectElement).value).toBe("p2");
  expect(window.location.pathname + window.location.hash).toBe("/console/v/item-project/item-x/p2");
});
