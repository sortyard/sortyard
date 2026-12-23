// A person who opens the console with All projects chosen can press any menu entry and get somewhere.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "./App";
import ITEM from "../../src/sortyard/console/views/item.json";
import ITEM_DECISIONS from "../../src/sortyard/console/views/item-decisions.json";
import RUNS from "../../src/sortyard/console/views/runs.json";

const VIEWS = [ITEM, ITEM_DECISIONS, RUNS].map((v) => ({ ...v, builtin: true, route: v.spec.route }));
const RUN = { id: "run-1", item_id: "item-of-p2", project_id: "p2", stage: "build", state: "running" };

let calls: string[];
beforeEach(() => {
  calls = [];
  sessionStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
  history.replaceState(null, "", "/console/");
  vi.stubGlobal("fetch", async (url: string) => {
    calls.push(url);
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", project_id: null, expires_at: "x" });
    const path = url.replace("/v1/workspaces/ws-1", "");
    if (path === "/views") return Response.json({ items: VIEWS });
    const view = VIEWS.find((v) => path === `/views/${v.id}`);
    if (view) return Response.json(view);
    if (path === "/item-projects") return Response.json({ items: ["p1", "p2"].map((project_id) => ({ project_id, counts: {} })) });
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
  await waitFor(() => expect(calls.some((u) => u.includes("/items/item-x"))).toBe(true));
  expect(screen.getByRole("region", { name: "Item" })).toBeTruthy();
  // The item's decisions are reached from the item.
  fireEvent.click(within(screen.getByRole("main")).getByRole("button", { name: "Item decisions" }));
  await waitFor(() => expect(calls.some((u) => u.includes("/decisions?task_id=item-x"))).toBe(true));
  expect(window.location.pathname).toBe("/console/v/item-decisions/item-x");
});
