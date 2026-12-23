import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";

// A contract-level fake of the two reads Settings › Usage makes, as spec/openapi.json describes
// them: listCredentials and getUsage.
const WS = "/v1/workspaces/ws-1";
const NOW = new Date(2026, 11, 23, 15, 30); // a Wednesday, in the viewer's zone
const UNTIL = new Date(2026, 11, 25, 9, 0);

const credential = (kind: string, name: string, until: Date | null = null) => ({
  kind,
  name,
  set: true,
  keys: [],
  updated_at: null,
  updated_by: null,
  status: null,
  capacity: until ? { state: "exhausted", until: until.toISOString() } : { state: "ok", until: null },
});
const stage = (project_id: string, name: string, jobs: number, minutes: number, output: number, without = 0) => ({
  project_id,
  stage: name,
  jobs,
  duration_ms: minutes * 60_000,
  turns: jobs,
  input_tokens: 7,
  output_tokens: output,
  cache_read_tokens: 7,
  cache_write_tokens: 7,
  stays_without_stats: without,
});

function fakeApi(role: string, broken = false) {
  const fn = vi.fn(async (url: string, _init?: RequestInit) => {
    if (url === "/v1/session")
      return Response.json({ workspace_id: "ws-1", role, project_id: null, expires_at: "2027-01-01T00:00:00Z" });
    if (url === `${WS}/item-projects` || url === `${WS}/views`) return Response.json({ items: [] });
    if (broken && (url === `${WS}/credentials` || url.startsWith(`${WS}/usage?`))) {
      const detail = url.includes("/usage?") ? "the ledger is closed" : "the credential store could not be opened";
      return Response.json({ type: "about:blank", title: "Unavailable", status: 503, detail }, { status: 503 });
    }
    if (url === `${WS}/credentials`)
      return Response.json({
        kinds: [
          { kind: "byos/claude", keys: [], credentials: [credential("byos/claude", "main"), credential("byos/claude", "second", UNTIL)] },
          { kind: "byos/codex", keys: [], credentials: [credential("byos/codex", "default")] },
        ],
      });
    if (url.startsWith(`${WS}/usage?`)) {
      const query = new URL(url, "http://console").searchParams;
      if ((query.get("to") ?? "") <= (query.get("from") ?? ""))
        return Response.json({ type: "about:blank", title: "Bad Request", status: 400, detail: "to is after from" }, { status: 400 });
      return Response.json({
        from: query.get("from"),
        to: query.get("to"),
        items: [
          stage("alpha", "building", 2, 30, 1000, 1),
          stage("beta", "building", 3, 80, 40000),
          stage("beta", "reviewing", 1, 15, 2000, 2),
          stage("beta", "specifying", 0, 0, 0, 1),
          stage("gamma", "building", 0, 0, 0, 1),
        ],
      });
    }
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: NOW });
  sessionStorage.clear();
  localStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

async function openUsage() {
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  fireEvent.click(await screen.findByRole("button", { name: "Usage" }));
  return {
    accounts: within(await screen.findByRole("region", { name: "Model accounts" })),
    usage: within(await screen.findByRole("region", { name: "Usage by project" })),
  };
}
const rows = (usage: Pick<typeof screen, "getAllByRole">) =>
  usage.getAllByRole("row").slice(1).map((r) => within(r).getAllByRole("cell").map((c) => c.textContent?.replace(/^[▸▾] /, "")));

test("CASE 1: each model account is listed by name, and one that is out shows until when", async () => {
  fakeApi("admin");
  const { accounts } = await openUsage();
  expect((await accounts.findByRole("listitem", { name: "Claude Code main" })).textContent).toContain("has room");
  const time = UNTIL.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  expect(accounts.getByRole("listitem", { name: "Claude Code second" }).textContent).toContain(
    `out until ${UNTIL.toLocaleDateString()} ${time}`,
  );
  expect(accounts.getByRole("listitem", { name: "Codex (ChatGPT) default" }).textContent).toContain("has room");
});

test("CASE 2: this week is asked from Monday 00:00, one row a project, which opens to its stages", async () => {
  const fn = fakeApi("admin");
  const { usage } = await openUsage();
  const asked = () => {
    const url = fn.mock.calls.map(([u]) => u).filter((u) => u.startsWith(`${WS}/usage?`)).at(-1) ?? "";
    const query = new URL(url, "http://console").searchParams;
    return [query.get("from"), query.get("to")];
  };
  fireEvent.click(usage.getByRole("button", { name: "Today" }));
  await usage.findByRole("table");
  expect(asked()).toEqual([new Date(2026, 11, 23).toISOString(), NOW.toISOString()]);
  fireEvent.click(usage.getByRole("button", { name: "Last 30 days" }));
  await usage.findByRole("table");
  expect(asked()).toEqual([new Date(2026, 10, 23, 15, 30).toISOString(), NOW.toISOString()]);
  fireEvent.click(usage.getByRole("button", { name: "This week" }));
  await usage.findByRole("table");
  expect(asked()).toEqual([new Date(2026, 11, 21).toISOString(), NOW.toISOString()]);

  const beta = ["beta", "7", "1 h 35 min", (42000).toLocaleString()];
  const alpha = ["alpha", "3", "30 min", (1000).toLocaleString()];
  const gamma = ["gamma", "1", "—", "—"]; // its only job kept no numbers
  expect(rows(usage)).toEqual([beta, alpha, gamma]);
  expect(usage.getByText("5 jobs kept no numbers")).toBeTruthy();
  fireEvent.click(usage.getByRole("button", { name: "beta" }));
  expect(rows(usage)).toEqual([
    beta,
    ["building", "3", "1 h 20 min", (40000).toLocaleString()],
    ["reviewing", "3", "15 min", (2000).toLocaleString()],
    ["specifying", "1", "—", "—"],
    alpha,
    gamma,
  ]);
});

test("CASE 2: at the midnight a period starts it is empty, not an error, and choosing it again reads it", async () => {
  const monday = new Date(2026, 11, 21);
  vi.setSystemTime(monday);
  const fn = fakeApi("admin");
  const asked = () => fn.mock.calls.filter(([u]) => u.startsWith(`${WS}/usage?`)).length;
  const { usage } = await openUsage();
  for (const name of ["This week", "Today"]) {
    fireEvent.click(usage.getByRole("button", { name }));
    expect(await usage.findByText("No job ended in this period.")).toBeTruthy();
    expect(usage.queryByRole("alert")).toBeNull();
  }
  expect(asked()).toBe(0);
  vi.setSystemTime(monday.getTime() + 1);
  fireEvent.click(usage.getByRole("button", { name: "Today" }));
  await usage.findByRole("table");
  expect(asked()).toBe(1);
});

test("CASE 3: a viewer sees the same page", async () => {
  const fn = fakeApi("viewer");
  const { accounts, usage } = await openUsage();
  expect(await accounts.findAllByRole("listitem")).toHaveLength(3);
  await usage.findByRole("table");
  expect(rows(usage).map(([project]) => project)).toEqual(["beta", "alpha", "gamma"]);
  expect(fn.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
});

test("CASE 3: an API error shows its message and nothing invented", async () => {
  fakeApi("viewer", true);
  const { accounts, usage } = await openUsage();
  expect((await accounts.findByRole("alert")).textContent).toContain("the credential store could not be opened");
  expect((await usage.findByRole("alert")).textContent).toContain("the ledger is closed");
  expect(accounts.queryAllByRole("listitem")).toHaveLength(0);
  expect(accounts.queryByText("No model account is set.")).toBeNull();
  expect(usage.queryByRole("table")).toBeNull();
  expect(usage.queryByText("No job ended in this period.")).toBeNull();
});
