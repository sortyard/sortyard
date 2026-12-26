// The built-in Board (src/sortyard/console/views/board.json) in the console itself: a project's
// open items in four columns, opened from the navigation, the page's choice or the Overview.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import ITEM_FIXTURE from "./item-view.fixture.json";

const BUILT_IN = Object.values(
  import.meta.glob("../../../src/sortyard/console/views/*.json", { eager: true, import: "default" }) as Record<string, { id: string; title: string; spec: { route: string } }>,
).map((v) => ({ ...v, builtin: true, version: null, created_by: null, updated_at: null, route: v.spec.route }));

const HOUR = 3_600_000;
const item = (id: string, title: string, state: string | null, state_kind: string | null, owner: string | null, hours: number) => ({
  id, title, state, state_kind, owner, milestone_id: null, lane: "l", repository: "o/r",
  entered_at: state === null ? null : new Date(Date.now() - hours * HOUR - 60_000).toISOString(),
});
type Item = ReturnType<typeof item>;
const ITEMS: Record<string, Item[]> = {
  p1: [
    item("done", "Already merged", "merged", "terminal", null, 9),
    item("gone", "Taken back", "withdrawn", "terminal", null, 9),
    item("ask", "Pick a design", "decision", "decision", "decision-service", 2),
    item("esc", "Answer the review", "escalated", "need", "person", 3),
    // A person's in any state a table gives them, whatever its kind.
    item("approve", "Approve the build", "approving", "work", "person", 4),
    item("held", "Held for a person", "on-hold", "queue", "person", 6),
    item("build", "Being built", "building", "work", "executor", 1),
    item("ci", "Held by CI", "waiting-on-ci", "need", "need", 5),
    item("line", "Next in line", "admitted", "queue", "scheduler", 26),
    item("new", "Just filed", null, null, null, 0),
  ],
  p2: [item("other", "Other project's work", "building", "work", "executor", 1)],
  idle: [item("old", "Merged long ago", "merged", "terminal", null, 99)],
};
let refuse: string | undefined;
let hold: string | undefined;
let itemReads: URL[];

function serve() {
  vi.stubGlobal("fetch", vi.fn(async (u: string) => {
    const url = new URL(u, "http://console");
    const path = url.pathname.replace("/v1/workspaces/ws-1", "");
    if (path === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", subject: "s", scope: null });
    if (path === "/views") return Response.json({ items: BUILT_IN });
    if (path === "/item-projects")
      return Response.json({ items: Object.keys(ITEMS).map((project_id) => ({ project_id, counts: { queue: 0, work: 0, need: 0, decision: 0 } })) });
    const view = BUILT_IN.find((v) => path === `/views/${v.id}`);
    if (view) return Response.json(view);
    const project = /^\/projects\/([^/]+)\/items$/.exec(path)?.[1];
    if (project) {
      itemReads.push(url);
      const kind = url.searchParams.get("state_kind");
      if (kind && kind === hold) return new Promise<Response>(() => {});
      if (kind && kind === refuse) return Response.json({ detail: "no" }, { status: 500 });
      return Response.json({ items: ITEMS[project].filter((i) => kind === null || (i.state_kind ?? "queue") === kind), next_cursor: null });
    }
    const [, id, part] = /^\/items\/([^/]+)(\/[a-z]+)?$/.exec(path) ?? [];
    const opened = Object.values(ITEMS).flat().find((i) => i.id === id);
    if (opened && !part) return Response.json({ ...ITEM_FIXTURE.getItem, ...opened });
    if (opened && part === "/runs") return Response.json(ITEM_FIXTURE.listItemRuns);
    if (opened && part === "/findings") return Response.json(ITEM_FIXTURE.getItemFindings);
    if (path === "/eval-runs") return Response.json(ITEM_FIXTURE.listEvalRuns);
    return Response.json({ detail: "not served here" }, { status: 404 });
  }));
}
function openConsole(path: string) {
  history.replaceState(null, "", path);
  render(<App />);
}
const columns = () =>
  Object.fromEntries(
    [...document.querySelectorAll("section section")].map((s) => [
      s.querySelector("h4 > span")!.textContent,
      within(s as HTMLElement).queryAllByRole("link").map((a) => a.textContent),
    ]),
  );
const BOARD_P1 = {
  "Waiting on a person": [expect.stringMatching(/Pick a design.*decision.*2h 1m/), expect.stringMatching(/Answer the review.*escalated.*3h 1m/), expect.stringMatching(/Approve the build.*approving.*4h 1m/), expect.stringMatching(/Held for a person.*on-hold.*6h 1m/)],
  "In work": [expect.stringMatching(/Being built.*building.*1h 1m/)],
  "Waiting on something else": [expect.stringMatching(/Held by CI.*waiting-on-ci.*5h 1m/)],
  Queued: [expect.stringMatching(/Next in line.*admitted.*1d 2h/), expect.stringMatching(/Just filed/)],
};
const boardEntry = () => screen.findByRole("button", { name: "Board" });

beforeEach(() => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  refuse = hold = undefined;
  itemReads = [];
  serve();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  sessionStorage.clear();
  history.replaceState(null, "", "/");
});

test("CASE 1: with a project picked, the Board shows its open items in the four columns, and none that ended", async () => {
  openConsole("/console/");
  const picker = await screen.findByLabelText("Project");
  await within(picker).findByRole("option", { name: "p1" });
  fireEvent.change(picker, { target: { value: "p1" } });
  fireEvent.click(await boardEntry());
  await waitFor(() => expect(columns()).toEqual(BOARD_P1));
  expect(Object.keys(columns())).toEqual(Object.keys(BOARD_P1));
  expect(document.body.textContent).not.toMatch(/Already merged|Taken back|Other project/);
  // Only open work is read, never the whole history.
  expect(itemReads.map((u) => u.searchParams.get("state_kind")).sort()).toEqual(["decision", "need", "queue", "work"]);
});

test("CASE 2: with no project picked, the page asks for one, and choosing opens its board", async () => {
  openConsole("/console/");
  fireEvent.click(await boardEntry());
  expect(await screen.findByText("Choose a project to see this.")).toBeTruthy();
  fireEvent.click(await screen.findByRole("button", { name: "p1" }));
  await waitFor(() => expect(columns()).toEqual(BOARD_P1));
});

test("CASE 3: a click on a card opens that item", async () => {
  openConsole("/console/board/p1");
  fireEvent.click(await screen.findByText("Answer the review"));
  await waitFor(() => expect(window.location.hash).toBe("#/items/esc"));
  // The item's own page, with its data: its title as the heading, its id, and no error.
  expect(await screen.findByRole("heading", { level: 2, name: "Answer the review" })).toBeTruthy();
  const page = within(document.querySelector<HTMLElement>("#view-item")!);
  expect(page.getByText("esc")).toBeTruthy();
  expect(page.getByText("escalated")).toBeTruthy();
  await waitFor(() => expect(page.queryByText("Loading…")).toBeNull());
  expect(screen.queryByRole("alert")).toBeNull();
});

test("CASE 4: a project name on the Overview opens its board", async () => {
  openConsole("/console/overview/p2");
  fireEvent.click(await screen.findByRole("link", { name: "p1" }));
  await waitFor(() => expect(columns()).toEqual(BOARD_P1));
});

test("CASE 5: a project with no open work says so", async () => {
  openConsole("/console/board/idle");
  expect(await screen.findByText("No open work in this project")).toBeTruthy();
  expect(columns()).toEqual({});
});

test("a board with a list still loading, or one that failed, never says there is no open work", async () => {
  hold = "work";
  openConsole("/console/board/idle");
  await waitFor(() => expect(itemReads).toHaveLength(4));
  expect(await screen.findByText("Loading…")).toBeTruthy();
  expect(screen.queryByText("No open work in this project")).toBeNull();
  cleanup();
  hold = undefined;
  refuse = "work";
  openConsole("/console/board/idle");
  expect((await screen.findByRole("alert")).textContent).toContain("/work (listItems)");
  await waitFor(() => expect(screen.queryByText("Loading…")).toBeNull());
  expect(screen.queryByText("No open work in this project")).toBeNull();
});
