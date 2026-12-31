// Home, whose cards each say what they know, and nothing before they know it.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";

beforeEach(() => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

test("CASE 1-3: Home shows what waits, runs, needs a sign-in and was merged, each leading to it; a card that fails says so alone; with nothing open it says so", async () => {
  const at = new Date(Date.now() - 12 * 60_000).toISOString();
  const ask = (item_id: string, title: string, held: number, asked = ["operator"]) => ({ item_id, title, held, held_ids: [], asked, answers: ["direct"], blockers: [], cause: "stuck", stop_cause: "stuck", state: "escalated", entered_at: at, stay_entered_at: at, deadline: null, acting: "person-must-answer" });
  const stay = (item_id: string, title: string, state: string, state_kind: string, owner: string | null) => ({ item_id, title, detail: {}, cause: "outcome", limit: null, state, state_kind, owner, sequence: 1, dispatch: 1, attempt: 1, entered_at: at, left_at: null, deadline: null });
  const project = (project_id: string, asks: number, work: number) => ({ project_id, asks, counts: { queue: 0, work, need: asks, decision: 0, terminal: 1 } });
  const item = (id: string, title: string, state: string, state_kind: string, owner: string) => ({ id, project_id: "p1", title, lane: null, repository: null, spec: null, blocked_by: [], blocks: [], detail: {}, state, state_kind, owner, entered_at: at, question: null, stop: null });
  const items: Record<string, object> = {
    a2: { ...item("a2", "Choose the queue", "escalated", "need", "person"), question: { cause: "stuck", answers: ["direct"] } },
    r1: item("r1", "Build the screen", "building", "work", "executor"),
  };
  const today = new Date().toISOString().slice(0, 10);
  let projects = [project("p1", 5, 1), project("p2", 0, 0)];
  let scope: string | null = null;
  let runsFail = false;
  let subscriptionsAnswer = Promise.resolve();
  let state = "expired";
  vi.stubGlobal("fetch", vi.fn(async (u: string) => {
    const url = new URL(u, "http://console");
    const path = url.pathname.replace("/v1/workspaces/ws-1", "");
    const of = url.searchParams.get("project_id");
    if (path === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "operator", project_id: scope, expires_at: "x" });
    const [, id, part] = /^\/items\/(\w+)(\/\w+)?$/.exec(path) ?? [];
    if (id in items) return Response.json(part === undefined ? items[id] : part === "/findings" ? { open: 0, rounds: [] } : { items: [] });
    if (path === "/item-projects") return Response.json({ items: projects });
    if (path === "/projects/p1/asks") return Response.json({ asks: [ask("a1", "Least held up", 0), ask("a2", "Choose the queue", 9), ask("a3", "Third", 2), ask("a4", "Second", 3), ask("a5", "Not yours", 99, ["admin"])] });
    if (path === "/runs" && runsFail) return Response.json({ detail: "down" }, { status: 503 });
    // An ended item's last stay is open too. m2's table names its withdrawal "merged". m3 was merged after the throughput was read.
    if (path === "/runs" && of === "p1") return Response.json({ items: [stay("m3", "Merged since", "merged", "terminal", null), stay("m2", "Dropped", "merged", "terminal", null), stay("m1", "Merged already", "landed", "terminal", null), stay("r1", "Build the screen", "building", "work", "executor")], next_cursor: null });
    if (path === "/subscriptions") await subscriptionsAnswer;
    if (path === "/subscriptions") return Response.json({ items: [{ provider: "claude", kind: "byos/claude", credentials: [{ name: "team", state, reason: null }, { name: "spare", state: "valid", reason: null }] }] });
    if (path === "/item-throughput") return Response.json({ project_id: of, days: 7, window_start: `${today}T00:00:00+00:00`, window: { merged: of === "p1" ? 4 : 0 }, daily: [{ date: today, merged: of === "p1" ? 4 : 0 }], ended: of === "p1" ? [{ item_id: "m1", merged: true }, { item_id: "m2", merged: false }] : [] });
    return Response.json({ detail: "not served here" }, { status: 404 });
  }));
  const load = () => {
    cleanup();
    history.replaceState(null, "", "/console/");
    render(<App />);
  };
  const card = async (name: string) => within(await screen.findByRole("region", { name }));
  const links = (c: Awaited<ReturnType<typeof card>>) => c.getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")]);
  try {
    // CASE 1. The project picked at the top narrows nothing here.
    sessionStorage.setItem("sortyard.project", "p2");
    let answer = () => {};
    subscriptionsAnswer = new Promise((done) => (answer = done));
    load();
    expect((await card("Subscriptions")).getByRole("status").textContent).toBe("Loading…");
    await act(async () => answer());
    const waiting = await card("Waiting on you");
    expect(await waiting.findByText("4 asks wait on you.")).toBeTruthy();
    expect(links(waiting)).toEqual([
      [expect.stringMatching(/Choose the queue.*The fixer said it is stuck\./), "/console/inbox/a2"],
      [expect.stringMatching(/Second/), "/console/inbox/a4"],
      [expect.stringMatching(/Third/), "/console/inbox/a3"],
      ["See them all in the Inbox", "/console/inbox?project="],
    ]);
    const running = await card("Running now");
    await running.findByRole("link");
    expect(links(running)).toEqual([[expect.stringMatching(/Build the screen.*Building, for 12 min/), "/console/items/r1"]]);
    const merged = await card("Merged, last 7 days");
    await merged.findByText("4");
    expect(links(merged)).toEqual([["p14", "/console/v/-/home/merged/p1"], ["p20", "/console/v/-/home/merged/p2"]]);
    expect(merged.getByText(/Days are counted in UTC\./)).toBeTruthy();
    const subscriptions = await card("Subscriptions");
    expect(subscriptions.getByText("Claude, team").parentElement!.textContent).toContain("Not working: expired");
    expect(subscriptions.queryByText(/spare/)).toBeNull();
    // Each leads to what it shows.
    fireEvent.click(merged.getByRole("link", { name: /p1/ }));
    expect(await screen.findByText("4 items were merged.")).toBeTruthy();
    expect(within(screen.getByRole("list", { name: "Merged by day" })).getByText(today).parentElement!.textContent).toBe(`${today}4`);
    // Which items the number counts is said, and one merged after it was read is not listed.
    expect(links(within(screen.getByRole("list", { name: "Items that ended" })))).toEqual([
      [expect.stringMatching(/Dropped.*Ended without a merge, /), "/console/items/m2"],
      [expect.stringMatching(/Merged already.*Merged, /), "/console/items/m1"],
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Back to Home" }));
    fireEvent.click(await screen.findByRole("link", { name: /Choose the queue/ }));
    expect(await screen.findByText("How should it go on?")).toBeTruthy();
    expect(await screen.findByRole("button", { name: "Give direction" })).toBeTruthy();
    load();
    fireEvent.click(await screen.findByRole("link", { name: "See them all in the Inbox" }));
    expect(within(await screen.findByRole("list", { name: "Asks" })).getAllByRole("link")).toHaveLength(4);
    // The same address opened directly, with a project picked, shows every project's asks too.
    const everyAsk = window.location.pathname + window.location.search;
    cleanup();
    sessionStorage.setItem("sortyard.project", "p2");
    history.replaceState(null, "", everyAsk);
    render(<App />);
    expect(within(await screen.findByRole("list", { name: "Asks" })).getAllByRole("link")).toHaveLength(4);

    // CASE 2.
    runsFail = true;
    state = "valid";
    load();
    const failed = await card("Running now");
    expect(await failed.findByText("Could not read what is running.")).toBeTruthy();
    expect(await (await card("Waiting on you")).findByText("4 asks wait on you.")).toBeTruthy();
    expect(await (await card("Merged, last 7 days")).findByText("4")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Subscriptions" })).toBeNull();
    runsFail = false;
    fireEvent.click(failed.getByRole("button", { name: "Retry" }));
    fireEvent.click(await failed.findByRole("link", { name: /Build the screen/ }));
    expect(await screen.findByRole("heading", { name: "Build the screen" })).toBeTruthy();
    expect(await screen.findByText("Acts now:", { exact: false })).toBeTruthy();

    // CASE 3.
    projects = [project("p1", 0, 0)];
    scope = "p1";
    load();
    expect(await screen.findByText("Nothing is running and nothing waits on you.")).toBeTruthy();
    expect(await (await card("Merged, last 7 days")).findByText("4")).toBeTruthy();
    // A person confined to one project is told whose the subscriptions are, whatever their state.
    expect((await card("Subscriptions")).getByText("Set by the workspace's admins.")).toBeTruthy();
  } finally {
    history.replaceState(null, "", "/");
  }
});
