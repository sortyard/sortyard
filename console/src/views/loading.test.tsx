// What a view says before it knows: Loading until a binding's first answer, the empty text only for
// an answer that is empty, a long list's rows page by page, and no row lost to a refresh.
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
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
