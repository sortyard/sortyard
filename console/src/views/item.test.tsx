// The built-in item view (DESIGN §6.0, src/sortyard/console/views/item.json) rendered with what a
// viewer's API returns: one line per stay with its PR (a link), checks, failed checks, review
// verdict (the outcome that left the stay) and findings, cost as not recorded, the ledger events
// under the stay they belong to, and blocked_by/blocks as links to items.
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import view from "../../../src/sortyard/console/views/item.json";
import { ViewPage } from "./ViewPage";

const T = "2026-12-01T09:00:00.000Z";
const run = (sequence: number, state: string, state_kind: string, left: boolean, extra: object) => ({
  sequence,
  state,
  state_kind,
  owner: "worker",
  limit: null,
  reason: null,
  from_state: null,
  cause: "outcome",
  // Every stay entered in the same millisecond: events are placed by sequence, not time.
  entered_at: T,
  left_at: left ? T : null,
  dispatch: null,
  attempt: null,
  action: null,
  deadline: null,
  detail: {},
  ...extra,
});
const RUNS = [
  run(1, "building", "work", true, { dispatch: 7, attempt: 2, detail: { branch: "b", pull_request: 12, checks: ["ci"] } }),
  run(2, "checking", "work", true, { detail: { pull: 12, failed: ["lint"], checks_configured: true } }),
  run(3, "reviewing", "work", true, { detail: { findings: [{ kind: "security" }] } }),
  run(4, "merged", "terminal", false, {}),
];
const event = (sequence: number, to: string, outcome: string | null) => ({
  ts: T,
  transition: { name: "outcome", from: null, to },
  facts: { sequence, outcome },
});
const EVENTS = [event(1, "building", null), event(2, "checking", "built"), event(3, "reviewing", "passed"), event(4, "merged", "findings")];

function mockApi() {
  const fn = vi.fn(async (url: string) => {
    if (url === "/v1/workspaces/ws-1/views/item") return Response.json({ ...view, builtin: true });
    if (url === "/v1/workspaces/ws-1/items/R")
      return Response.json({
        id: "R",
        title: "Runs",
        project_id: "proj-a",
        repository: "acme/widgets",
        state: "merged",
        spec: { outcome: "It works", acceptance: [{ name: "a test", test: "tests/t.py" }] },
        blocked_by: ["A"],
        blocks: ["B"],
      });
    if (url === "/v1/workspaces/ws-1/items/R/runs") return Response.json({ items: RUNS });
    if (url === "/v1/workspaces/ws-1/items/R/timeline") return Response.json({ items: EVENTS, definitions: null });
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  sessionStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const field = (line: HTMLElement, label: string) => {
  const dt = within(line).getAllByText(label, { selector: "dt" })[0];
  return dt.parentElement!.querySelector("dd")!;
};

test("the chain view shows each stay with its PR, checks and verdict, and cost as not recorded", async () => {
  mockApi();
  const { container } = render(<ViewPage workspaceId="ws-1" target={{ viewId: "item", params: { item_id: "R" } }} />);
  expect(await screen.findByText("Runs")).toBeTruthy();
  await screen.findByText("building");
  const titles = ["building", "checking", "reviewing", "merged"];
  const lines = [...container.querySelectorAll("dl")].map((dl) => dl.parentElement!.parentElement as HTMLElement);
  expect(lines).toHaveLength(4);
  const line = (t: string) => lines[titles.indexOf(t)];

  // The PR, under either detail key, links to the repository's pull request.
  for (const t of ["building", "checking"]) {
    const a = field(line(t), "Pull request").querySelector("a")!;
    expect(a.getAttribute("href")).toBe("https://github.com/acme/widgets/pull/12");
  }
  expect(field(line("building"), "Checks").textContent).toBe('["ci"]');
  expect(field(line("building"), "Job").textContent).toBe("7 · 2");
  expect(field(line("checking"), "Failed checks").textContent).toBe('["lint"]');
  // The verdict is the outcome that left the review stay, as the ledger recorded it.
  expect(field(line("reviewing"), "Review verdict").textContent).toBe("findings");
  expect(field(line("reviewing"), "Findings").textContent).toBe('[{"kind":"security"}]');
  for (const l of lines) expect(field(l, "Cost").textContent).toBe("not recorded");

  // A terminal stay is done though it has not been left.
  expect(within(line("merged")).getByText("done")).toBeTruthy();
  expect(within(line("merged")).queryByText("running")).toBeNull();

  // Each stay's body holds its own ledger event, though all were entered in one millisecond.
  const bodies = [...container.querySelectorAll('[data-slot="trace-collapsible-content"]')].map((b) => b.textContent);
  expect(bodies).toHaveLength(4);
  titles.forEach((t, i) => expect(bodies[i]!.replace(/\s+/g, " ")).toBe(`${T} outcome ${t}`));

  // blocked_by and blocks link to the items they name.
  expect(screen.getByText("A").closest("a")!.getAttribute("href")).toContain("/items/A");
  expect(screen.getByText("B").closest("a")!.getAttribute("href")).toContain("/items/B");
});
