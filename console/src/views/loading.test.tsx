// Home, whose four parts each say what they know, and nothing before they know it.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

test("CASE 1-2: Home shows what waits, runs, is next and was merged, each leading to it, the canary only once it is picked; a slow or failed read holds up its own part alone", async () => {
  const start = Date.now();
  const ago = (minutes: number) => new Date(start - minutes * 60_000).toISOString();
  const today = new Date().toISOString().slice(0, 10);
  const ask = (item_id: string, title: string, held: number, asked = ["operator"]) => ({ item_id, title, held, held_ids: [], asked, answers: ["direct"], blockers: [], cause: "stuck", stop_cause: "stuck", state: "escalated", entered_at: ago(12), stay_entered_at: ago(12), deadline: null, acting: "person-must-answer" });
  const stay = (item_id: string, title: string, state: string, state_kind: string, owner: string | null, minutes: number) => ({ item_id, title, sequence: 3, dispatch: 1, attempt: 1, state, state_kind, owner, entered_at: ago(minutes), left_at: null, deadline: null });
  const queued = (id: string, title: string, minutes: number, blocked_by: string[] = [], state: string | null = "admitted", owner: string | null = "scheduler") => ({ id, title, state, owner, age_seconds: minutes * 60, blocked_by, ended_blockers: {} });
  const project = (project_id: string, asks: number, queue: number, work: number, terminal: number) => ({ project_id, asks, counts: { queue, work, need: asks, decision: 0, terminal } });
  const projects = [project("canary", 1, 1, 1, 1), project("p1", 5, 6, 1, 12), project("p2", 0, 1, 0, 1), project("empty", 0, 0, 0, 0)];
  const merges = Array.from({ length: 11 }, (_, n) => stay(`m${n}`, `Merge ${n}`, "landed", "terminal", null, 60 * (n + 2)));
  const asks: Record<string, object[]> = {
    canary: [ask("c1", "Canary asks", 0)],
    p1: [ask("a1", "Least held up", 0), ask("a2", "Choose the queue", 9), ask("a3", "Third", 2), ask("a4", "Second", 3), ask("a5", "Not yours", 99, ["admin"])],
  };
  const runs: Record<string, object[]> = {
    canary: [stay("c2", "Canary runs", "building", "work", "executor", 1), stay("c4", "Canary merged", "merged", "terminal", null, 2)],
    // An ended item's last stay is open too. x1's table names its withdrawal "merged".
    p1: [stay("x1", "Dropped", "merged", "terminal", null, 5), stay("r1", "Build the screen", "building", "work", "executor", 12), ...merges],
    p2: [stay("n1", "Merged in p2", "merged", "terminal", null, 90)],
  };
  // The queue read has every open item, the running one too.
  const queues: Record<string, object[]> = {
    canary: [queued("c3", "Canary next", 999)],
    p1: [queued("r1", "Build the screen", 500, [], "building", "executor"), queued("q9", "Blocked", 400, ["r1"]), queued("q1", "Next 1", 50), queued("q3", "Next 3", 30), queued("q4", "Next 4", 20), queued("q5", "Next 5", 10, [], null, null), queued("q6", "Next 6", 1)],
    p2: [queued("q2", "Next 2", 40)],
  };
  const slow = new Map<string, Promise<void>>();
  let runsFail = false;
  const read = vi.fn(async (u: string) => {
    const url = new URL(u, "http://console");
    const path = url.pathname.replace("/v1/workspaces/ws-1", "");
    const of = url.searchParams.get("project_id") ?? "";
    for (const [end, answer] of slow) if (path.endsWith(end)) await answer;
    if (path === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "operator", project_id: null, expires_at: "x" });
    if (path === "/item-projects") return Response.json({ items: projects });
    const [, id, part] = /^\/items\/(\w+)(\/runs)?$/.exec(path) ?? [];
    if (id && part) return Response.json({ items: [{ sequence: 1, state: "planning", state_kind: "work", entered_at: ago(125), left_at: ago(12), detail: {} }] });
    if (id) return Response.json({ id, project_id: "p1", title: id, repository: "o/r", state: "landed", state_kind: "terminal", owner: null, blocked_by: [], blocks: [], detail: { pull: id === "n1" ? 100 : Number(id.slice(1)) } });
    const [, name, list] = /^\/projects\/(\w+)\/(asks|queue)$/.exec(path) ?? [];
    if (list === "asks") return Response.json({ asks: asks[name] });
    if (list === "queue") return Response.json({ items: queues[name] });
    if (path === "/runs" && runsFail && url.searchParams.get("since") === null) return Response.json({ detail: "down" }, { status: 503 });
    if (path === "/runs") return Response.json({ items: runs[of], next_cursor: null });
    if (path === "/subscriptions") return Response.json({ items: [] });
    if (path === "/item-throughput") {
      const ended = runs[of].map((r) => r as ReturnType<typeof stay>).filter((r) => r.state_kind === "terminal").map((r) => ({ item_id: r.item_id, merged: r.item_id !== "x1" }));
      const merged = ended.filter((e) => e.merged).length;
      return Response.json({ project_id: of, window_start: ago(60 * 24 * 7), window: { merged }, daily: [{ date: today, merged }], ended });
    }
    return Response.json({ detail: "not served here" }, { status: 404 });
  });
  vi.stubGlobal("fetch", read);
  const load = () => {
    cleanup();
    history.replaceState(null, "", "/console/");
    render(<App />);
  };
  const part = async (name: string) => within(await screen.findByRole("region", { name }));
  const links = (c: Awaited<ReturnType<typeof part>>) => c.getAllByRole("link").map((a) => [a.textContent, a.getAttribute("href")]);
  const titles = ["Waiting on you", "Running now", "Next", "Merged"];
  try {
    // CASE 1. The four parts, in order, and nothing else.
    load();
    const merged = await part("Merged");
    await merged.findByText("Merge 0");
    expect(within(screen.getByRole("region", { name: "Home" })).getAllByRole("region").map((r) => r.getAttribute("aria-label"))).toEqual(titles);
    const waiting = await part("Waiting on you");
    expect(await waiting.findByText("4 asks wait on you.")).toBeTruthy();
    expect(links(waiting)).toEqual([
      [expect.stringMatching(/Choose the queue.*The fixer said it is stuck\./), "/console/inbox/a2"],
      [expect.stringMatching(/Second/), "/console/inbox/a4"],
      [expect.stringMatching(/Third/), "/console/inbox/a3"],
      ["See them all in the Inbox", "/console/inbox?project="],
    ]);
    const running = await part("Running now");
    await running.findByRole("link");
    expect(links(running)).toEqual([[expect.stringMatching(/p1.*Build the screen.*Building, for 12 min \(2 h 5 min in all\)/), "/console/items/r1"]]);
    const next = await part("Next");
    await next.findByText("Next 1");
    expect(links(next)).toEqual([1, 2, 3, 4, 5].map((n) => [expect.stringMatching(new RegExp(`${n === 2 ? "p2" : "p1"}Next ${n}$`)), `/console/items/q${n}`]));
    // The last ten of every project, each with its pull request, and the number that leads to the rest.
    expect(links(merged)).toEqual([
      [expect.stringMatching(/p2Merged in p21 h ago/), "/console/items/n1"],
      ["#100", "https://github.com/o/r/pull/100"],
      ...Array.from({ length: 9 }, (_, n) => [
        [expect.stringMatching(new RegExp(`p1Merge ${n}${n + 2} h ago`)), `/console/items/m${n}`],
        [`#${n}`, `https://github.com/o/r/pull/${n}`],
      ]).flat(),
      ["12 merged in the last 7 days", "/console/v/-/home/merged"],
    ]);
    const home = screen.getByRole("region", { name: "Home" });
    expect(home.textContent).not.toMatch(/canary|empty/i);
    fireEvent.change(screen.getByLabelText("Project"), { target: { value: "canary" } });
    for (const [name, title] of [["Waiting on you", /5 asks wait/], ["Running now", "Canary runs"], ["Next", "Canary next"], ["Merged", "Canary merged"]] as const)
      expect(await (await part(name)).findByText(title)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Project"), { target: { value: "" } });
    await waitFor(() => expect(home.textContent).not.toMatch(/canary/i));
    fireEvent.click(await merged.findByRole("link", { name: "12 merged in the last 7 days" }));
    expect(await screen.findByText("12 items were merged.")).toBeTruthy();
    expect(within(screen.getByRole("list", { name: "Merged by day" })).getByText(today).parentElement!.textContent).toBe(`${today}12`);
    // One that ended without a merge is said to be, whatever its table names that state.
    const ended = links(within(screen.getByRole("list", { name: "Items that ended" })));
    expect(ended).toHaveLength(13);
    expect(ended[0]).toEqual([expect.stringMatching(/Dropped.*Ended without a merge, /), "/console/items/x1"]);

    // CASE 2. Each part's own read is slow in turn: it alone waits.
    for (const [name, end] of [["Waiting on you", "/asks"], ["Running now", "/items/r1/runs"], ["Next", "/queue"], ["Merged", "/item-throughput"]]) {
      let answer = () => {};
      slow.set(end, new Promise((done) => (answer = done)));
      load();
      for (const other of titles.filter((t) => t !== name)) expect((await (await part(other)).findAllByRole("link")).length, `${other} beside ${name}`).toBeGreaterThan(0);
      expect((await part(name)).getByRole("status").textContent).toBe("Loading…");
      await act(async () => answer());
      expect((await (await part(name)).findAllByRole("link")).length).toBeGreaterThan(0);
      slow.clear();
    }
    runsFail = true;
    load();
    const failed = await part("Running now");
    expect(await failed.findByText("Could not read what is running.")).toBeTruthy();
    expect(await (await part("Merged")).findByText("Merge 0")).toBeTruthy();
    runsFail = false;
    fireEvent.click(failed.getByRole("button", { name: "Retry" }));
    expect(await failed.findByRole("link", { name: /Build the screen/ })).toBeTruthy();
  } finally {
    history.replaceState(null, "", "/");
  }
});
