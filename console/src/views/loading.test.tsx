// What a view says before it knows: Loading until a binding's first answer, the empty text only for
// an answer that is empty, a long list's rows page by page, and no row lost to a refresh. And Home,
// whose cards each say what they know.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../App";
import { CATALOG_ID } from "../catalog/registry";
import { ViewPage } from "./ViewPage";
import { routeParamNames } from "./runtime";

type Component = { id: string; component: string; empty?: string };
type View = { id: string; spec: { route: string; a2ui: unknown[]; bindings: unknown[] } };

const LISTS = ["Table", "Board", "Timeline", "Chart"];
const DEFAULT_EMPTY = ["no rows", "No items", "No entries", "No data"];
const BUILT_IN: View[] = Object.entries(
  import.meta.glob("../../../src/sortyard/console/views/*.json", { eager: true, import: "default" }) as Record<string, View["spec"] | View>,
).map(([file, v]) => ({ id: file.replace(/^.*\/|\.json$/g, ""), spec: "spec" in v ? v.spec : v }));

const lists = (v: View): Component[] =>
  (v.spec.a2ui as Record<string, { components?: Component[] } | undefined>[])
    .flatMap((m) => m.updateComponents?.components ?? m.createSurface?.components ?? [])
    .filter((c) => LISTS.includes(c.component));
const emptyTexts = (v: View) => [...DEFAULT_EMPTY, ...lists(v).flatMap((c) => c.empty ?? [])];

/** Serves the view; every other read is answered by `answer`. */
function serve(view: View, answer: (url: URL) => Response | Promise<Response>) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (u: string) =>
      u === `/v1/workspaces/ws-1/views/${view.id}`
        ? Response.json({ title: view.id, builtin: true, version: null, created_by: null, updated_at: null, route: view.spec.route, ...view })
        : answer(new URL(u, "http://console")),
    ),
  );
}
const open = (view: View) =>
  render(
    <ViewPage
      workspaceId="ws-1"
      target={{ viewId: view.id, params: Object.fromEntries(routeParamNames(view.spec.route).map((n) => [n, "x1"])) }}
    />,
  );
const loading = () => screen.queryAllByRole("status").filter((e) => e.textContent === "Loading…");
/** Every text the page showed at any commit from now on, not only the one it settled on. */
function watch(texts: string[]): string[] {
  const seen: string[] = [];
  const look = () => texts.forEach((t) => document.body.textContent!.includes(t) && seen.push(t));
  const o = new MutationObserver(look);
  o.observe(document.body, { childList: true, subtree: true, characterData: true });
  observers.push(o);
  return seen;
}
const observers: MutationObserver[] = [];
/** Answers given by the test, in its own time. */
function held() {
  const waiting: ((r: Response) => void)[] = [];
  return {
    waiting,
    read: () => new Promise<Response>((r) => void waiting.push(r)),
    give: (body: unknown, status = 200) => act(async () => waiting.shift()!(Response.json(body, { status }))),
  };
}

const EMPTY = "No items in this project";
const listView = (list: object, bindings: object[] = [{ path: "/items", operation: "listItems", params: { project_id: "{project_id}" }, refresh_seconds: 30 }]): View => ({
  id: "list",
  spec: {
    route: "/list/{project_id}",
    a2ui: [
      { version: "1.0", createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
      { version: "1.0", updateComponents: { surfaceId: "s", components: [{ id: "root", ...list }] } },
    ],
    bindings,
  },
});
const TABLE = listView({ component: "Table", rows: { "@path": "/items/items" }, empty: EMPTY, columns: [{ key: "title", header: "Title", kind: "text" }] });
const page = (n: number, next: string | null) => ({ items: [{ id: `i${n}`, title: `row ${n}` }], next_cursor: next });
const rows = () => screen.queryAllByText(/^row /).map((e) => e.textContent);

beforeEach(() => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
});
afterEach(() => {
  observers.splice(0).forEach((o) => o.disconnect());
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("CASE 1: before the first answer", () => {
  test("the built-in views are found, with their lists", () => {
    expect(BUILT_IN.length).toBeGreaterThan(10);
    for (const v of BUILT_IN) expect(lists(v).length, v.id).toBeGreaterThan(0);
  });

  test.each(BUILT_IN.map((v) => [v.id, v] as const))("every list of %s shows Loading and no empty text", async (_id, view) => {
    serve(view, () => new Promise<Response>(() => {}));
    const seen = watch(emptyTexts(view));
    open(view);
    await waitFor(() => expect(loading()).toHaveLength(lists(view).length));
    expect(seen).toEqual([]);
  });

  test("a Board shows Loading, not its columns counting 0, then its cards or its columns", async () => {
    const columns = [{ value: "queued", title: "Waiting line" }];
    for (const [items, card] of [[[{ id: "i1", title: "row 1", state: "queued" }], true], [[], false]] as const) {
      const api = held();
      const view = listView({ component: "Board", items: { "@path": "/items/items" }, group_by: "state", columns });
      serve(view, api.read);
      open(view);
      await waitFor(() => expect(loading()).toHaveLength(1));
      expect(screen.queryByText("Waiting line")).toBeNull();
      await api.give({ items, next_cursor: null });
      expect(await screen.findByText("Waiting line")).toBeTruthy();
      expect(rows()).toEqual(card ? ["row 1"] : []);
      expect(loading()).toHaveLength(0);
      cleanup();
    }
  });

  test("rows replace Loading without the empty text in between", async () => {
    const api = held();
    serve(TABLE, api.read);
    const seen = watch([EMPTY]);
    open(TABLE);
    await waitFor(() => expect(loading()).toHaveLength(1));
    await api.give(page(1, null));
    expect(await screen.findByText("row 1")).toBeTruthy();
    expect(loading()).toHaveLength(0);
    expect(seen).toEqual([]);
  });

  test("a failed read shows its error, neither Loading nor the empty text, and a later answer its rows", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const api = held();
    serve(TABLE, api.read);
    const seen = watch([EMPTY]);
    open(TABLE);
    await waitFor(() => expect(api.waiting).toHaveLength(1));
    await api.give({ detail: "down" }, 503);
    expect((await screen.findByRole("alert")).textContent).toContain("HTTP 503: down");
    expect(loading()).toHaveLength(0);
    await act(async () => void vi.advanceTimersByTime(30_000));
    await api.give(page(1, null));
    expect(await screen.findByText("row 1")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(seen).toEqual([]);
  });
});

describe("CASE 2: an empty answer", () => {
  test("shows the empty text in place of Loading", async () => {
    const api = held();
    serve(TABLE, api.read);
    open(TABLE);
    await waitFor(() => expect(loading()).toHaveLength(1));
    await api.give({ items: [], next_cursor: null });
    expect(await screen.findByText(EMPTY)).toBeTruthy();
    expect(loading()).toHaveLength(0);
  });

  test("an empty first page with more to read is not yet an empty list", async () => {
    const api = held();
    serve(TABLE, api.read);
    open(TABLE);
    await waitFor(() => expect(api.waiting).toHaveLength(1));
    await api.give({ items: [], next_cursor: "c2" });
    await waitFor(() => expect(api.waiting).toHaveLength(1));
    expect(loading()).toHaveLength(1);
    expect(screen.queryByText(EMPTY)).toBeNull();
    await api.give({ items: [], next_cursor: null });
    expect(await screen.findByText(EMPTY)).toBeTruthy();
  });
});

describe("CASE 3: a list of three pages", () => {
  test("shows each page's rows before the next is read", async () => {
    const api = held();
    serve(TABLE, api.read);
    const seen = watch([EMPTY]);
    open(TABLE);
    await waitFor(() => expect(api.waiting).toHaveLength(1));
    await api.give(page(1, "c2"));
    await waitFor(() => expect(rows()).toEqual(["row 1"]));
    await api.give(page(2, "c3"));
    await waitFor(() => expect(rows()).toEqual(["row 1", "row 2"]));
    expect(screen.queryByRole("button", { name: /Load more/ })).toBeNull();
    await api.give(page(3, null));
    await waitFor(() => expect(rows()).toEqual(["row 1", "row 2", "row 3"]));
    expect(seen).toEqual([]);
  });
});

describe("CASE 4: during a refresh", () => {
  test("no row disappears until the whole new answer is in", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const api = held();
    serve(TABLE, api.read);
    open(TABLE);
    await waitFor(() => expect(api.waiting).toHaveLength(1));
    for (const p of [page(1, "c2"), page(2, "c3"), page(3, null)]) await api.give(p);
    const all = ["row 1", "row 2", "row 3"];
    await waitFor(() => expect(rows()).toEqual(all));
    await act(async () => void vi.advanceTimersByTime(30_000));
    const counts: number[] = [];
    const o = new MutationObserver(() => counts.push(rows().length));
    o.observe(document.body, { childList: true, subtree: true, characterData: true });
    observers.push(o);
    await api.give(page(1, "c2"));
    expect(rows()).toEqual(all);
    await api.give(page(2, "c3"));
    expect(rows()).toEqual(all);
    await api.give({ items: [...page(3, null).items, ...page(4, null).items], next_cursor: null });
    await waitFor(() => expect(rows()).toEqual([...all, "row 4"]));
    expect(Math.min(...counts)).toBeGreaterThanOrEqual(3);
    expect(loading()).toHaveLength(0);
  });

  test("a refresh that starts before the first read ends takes back none of its rows", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const api = held();
    serve(TABLE, api.read);
    open(TABLE);
    await waitFor(() => expect(api.waiting).toHaveLength(1));
    await api.give(page(1, "c2"));
    await api.give(page(2, "c3"));
    await waitFor(() => expect(rows()).toEqual(["row 1", "row 2"]));
    await act(async () => void vi.advanceTimersByTime(30_000));
    expect(api.waiting).toHaveLength(2); // the first read's third page, the refresh's first
    const third = api.waiting.shift()!;
    await api.give(page(1, "c2"));
    expect(rows()).toEqual(["row 1", "row 2"]);
    await act(async () => third(Response.json(page(3, null))));
    await waitFor(() => expect(rows()).toEqual(["row 1", "row 2", "row 3"]));
  });

  // older-read-replaces-visible-refresh-rows: the refresh's pages are on screen first; the older
  // first read then lands, whole or failed or with one more page, and none of it is shown.
  test.each([
    ["whole", page(1, null), 200],
    ["failed", { detail: "down" }, 503],
    ["with more to read", page(1, "c2"), 200],
  ])("an older read that lands %s takes back none of a refresh's rows", async (_, body, status) => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const api = held();
    serve(TABLE, api.read);
    open(TABLE);
    await waitFor(() => expect(api.waiting).toHaveLength(1));
    await act(async () => void vi.advanceTimersByTime(30_000));
    expect(api.waiting).toHaveLength(2);
    const older = api.waiting.shift()!;
    await api.give(page(2, "c3"));
    await waitFor(() => expect(rows()).toEqual(["row 2"]));
    const refresh = api.waiting.shift()!; // its second page
    const seen = watch(["row 1", "HTTP 503"]);
    await act(async () => older(Response.json(body, { status })));
    expect(rows()).toEqual(["row 2"]);
    if (status === 200 && "next_cursor" in body && body.next_cursor) {
      await waitFor(() => expect(api.waiting).toHaveLength(1));
      await api.give(page(1, null)); // the older read's last page
      expect(rows()).toEqual(["row 2"]);
    }
    await act(async () => refresh(Response.json(page(3, null))));
    await waitFor(() => expect(rows()).toEqual(["row 2", "row 3"]));
    expect(seen).toEqual([]);
  });

  test("a 'load more' that lands after a refresh changed the rows it reads on from takes back none of them", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    // 21 pages of one row each; `version` names the rows of each read of page 1.
    let version = "old";
    const stopped: (() => void)[] = [];
    let stop = (_p: number) => false;
    serve(TABLE, async (u) => {
      const p = Number(u.searchParams.get("cursor") ?? 1);
      const title = p === 1 ? `row ${version}` : `row ${p}`;
      if (stop(p)) await new Promise<void>((r) => void stopped.push(r));
      return Response.json({ items: [{ id: `i${p}`, title }], next_cursor: p < 21 ? `${p + 1}` : null });
    });
    open(TABLE);
    const more = () => screen.findByRole("button", { name: /Load more \(/ });
    await more();
    // The button is on screen a commit before the rows: Surfaces writes the answer in an effect.
    await waitFor(() => expect(rows()).toHaveLength(20));
    // A refresh is under way, then the viewer asks for more, then the refresh lands.
    version = "new";
    stop = (p) => p === 20 || p === 21;
    await act(async () => void vi.advanceTimersByTime(30_000));
    await waitFor(() => expect(stopped).toHaveLength(1));
    await act(async () => (await more()).click());
    await waitFor(() => expect(stopped).toHaveLength(2));
    stop = () => false;
    await act(async () => stopped[0]());
    await waitFor(() => expect(rows()).toContain("row new"));
    const seen = watch(["row old"]);
    await act(async () => stopped[1]());
    await waitFor(() => expect(rows()).toHaveLength(21));
    expect(rows()).toContain("row new");
    expect(rows()).toContain("row 21");
    expect(seen).toEqual([]);
    expect(screen.queryByRole("button", { name: /Load/ })).toBeNull();
  });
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
    // A saved view may have the route "/": the address of Home is Home's all the same.
    if (path === "/views") return Response.json({ items: [{ ...TABLE, title: "Taken", spec: { ...TABLE.spec, route: "/" } }] });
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
