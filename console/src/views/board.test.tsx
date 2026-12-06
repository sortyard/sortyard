// The built-in board view (DESIGN §6 view 1; src/sortyard/console/views/board.json): read with the
// session token for the picked project, it shows the project's counts by state kind as Stat tiles
// and its queue as a Board, one column per state, each card with its reason and blockers and a
// link to the item.
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import board from "../../../src/sortyard/console/views/board.json";
import { viewErrors } from "./runtime";
import { ViewPage } from "./ViewPage";

const QUEUE = {
  items: [
    { id: "sy-1", title: "Ship the board", milestone_id: null, risk_tier: "low", state: "working", owner: "worker", limit: "1 hour", reason: null, entered_at: null, age_seconds: 125, blocked_by: [], ended_blockers: {} },
    { id: "sy-2", title: "Wire the picker", milestone_id: null, risk_tier: "low", state: "queued", owner: "conductor", limit: null, reason: "waits on its blocker", entered_at: null, age_seconds: 90061, blocked_by: ["sy-1", "sy-0"], ended_blockers: { "sy-0": "withdrawn" } },
    { id: "lane:job", title: "Draw the tiles", milestone_id: null, risk_tier: "low", state: "working", owner: "worker", limit: null, reason: null, entered_at: null, age_seconds: 3, blocked_by: [], ended_blockers: {} },
  ],
};
const COUNTS = { items: [{ project_id: "proj a", counts: { queue: 7, work: 2, need: 1, decision: 4, terminal: 11 } }] };

beforeEach(() => {
  sessionStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function mockApi() {
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    if (url === "/v1/workspaces/ws-1/views/board") return Response.json({ ...board, builtin: true });
    if (url === "/v1/workspaces/ws-1/item-projects?project_id=proj+a") return Response.json(COUNTS);
    if (url === "/v1/workspaces/ws-1/projects/proj%20a/queue") return Response.json(QUEUE);
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

test("board.json is a view the console runtime accepts", () => {
  expect(viewErrors(board.spec)).toEqual([]);
  expect(board.spec.route).toBe("/board/{project_id}");
});

test("the board renders a fake queue answer as columns with reasons and links", async () => {
  const fn = mockApi();
  const { container } = render(<ViewPage workspaceId="ws-1" target={{ viewId: "board", params: { project_id: "proj a" } }} />);
  expect(await screen.findByText("Ship the board")).toBeTruthy();
  expect(await screen.findByText("11")).toBeTruthy();

  // Stat tiles: the picked project's counts by state kind.
  const text = container.textContent ?? "";
  for (const s of ["Queued", "7", "Working", "2", "Needs", "1", "Decisions", "4", "Ended", "11"]) expect(text).toContain(s);

  // Columns by state, in order of first appearance, with their cards.
  const columns = Array.from(container.querySelectorAll("section")).map((s) => ({
    title: s.querySelector("h4 > span")?.textContent,
    cards: Array.from(s.querySelectorAll(":scope > a, :scope > div")).map((x) => x.textContent ?? ""),
  }));
  expect(columns.map((c) => c.title)).toEqual(["working", "queued"]);
  expect(columns.map((c) => c.cards.length)).toEqual([2, 1]);
  expect(columns[1].cards[0]).toContain("Reason: waits on its blocker");
  // A blocker that ended without merging is named with its terminal state.
  expect(columns[1].cards[0]).toContain("Blocked by: sy-1, sy-0 (withdrawn)");
  expect(columns[1].cards[0]).toContain("conductor");
  expect(columns[0].cards[0]).toContain("2m 5s");

  // Every card links to its item.
  const hrefs = Array.from(container.querySelectorAll("section a")).map((a) => a.getAttribute("href"));
  expect(hrefs.sort()).toEqual(["#/items/lane%3Ajob", "#/items/sy-1", "#/items/sy-2"]);

  // A project with no items: its counts list it with zeros, and every tile shows 0, not blank.
  cleanup();
  vi.stubGlobal("fetch", vi.fn(async (url: string) =>
    url === "/v1/workspaces/ws-1/views/board" ? Response.json({ ...board, builtin: true })
    : url.includes("/item-projects") ? Response.json({ items: [{ project_id: "proj a", counts: { queue: 0, work: 0, need: 0, decision: 0, terminal: 0 } }] })
    : Response.json({ items: [] })));
  const empty = render(<ViewPage workspaceId="ws-1" target={{ viewId: "board", params: { project_id: "proj a" } }} />);
  expect(await screen.findByText("No items")).toBeTruthy();
  await waitFor(() => expect((empty.container.textContent ?? "").match(/0/g)?.length).toBe(5));

  // Read-only: only GETs, each with the session token.
  for (const [, init] of fn.mock.calls) expect((init?.method ?? "GET").toUpperCase()).toBe("GET");
});
