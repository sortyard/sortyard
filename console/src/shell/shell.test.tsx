import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import stylesheet from "../index.css?inline";
import { CATALOG_ID } from "../catalog/registry";
// Static imports: a dynamic import() inside a test is a module load at test time, which the vitest
// mocker can fail ("chunk failed to load") on a loaded CI runner.
import { routeFromHash } from "./Shell";
import { apiGet, clearSession, getToken, setToken } from "./session";

const SESSION = { workspace_id: "ws-1", role: "operator", project_id: null, expires_at: "x" };

function mockApi(sessionStatus = 200, projectsStatus = 200) {
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: sessionStatus });
    if (url.endsWith("/item-projects"))
      return new Response(JSON.stringify({ items: [{ project_id: "p1", counts: {} }] }), {
        status: projectsStatus,
      });
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function signIn() {
  // The token field shows once the startup check found no session (waited for only then: a
  // test on fake timers has it already).
  const field = screen.queryByLabelText("API token") ?? (await screen.findByLabelText("API token"));
  fireEvent.change(field, { target: { value: "sy_secret" } });
  fireEvent.click(screen.getByText("Sign in"));
}

test("a valid token reaches the shell with role and workspace; token only in sessionStorage", async () => {
  const fn = mockApi();
  render(<App />);
  await signIn();
  await screen.findByText("operator");
  expect(screen.getByTestId("workspace").textContent).toBe("ws-1");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  expect(JSON.stringify({ ...localStorage })).not.toContain("sy_secret");
  for (const [url] of fn.mock.calls) expect(String(url)).not.toContain("sy_secret");
  await screen.findByText("p1");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "p1" } });
  expect(sessionStorage.getItem("sortyard.project")).toBe("p1");
  fireEvent.click(screen.getByText("Sign out"));
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
  await screen.findByText("Sign in to Sortyard");
});

test("a rejected token stays on sign-in", async () => {
  mockApi(401);
  render(<App />);
  await signIn();
  await screen.findByRole("alert");
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
});

test("a 401 on any call returns to sign-in", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  mockApi(200, 401);
  render(<App />);
  await waitFor(() => expect(screen.getByText("Sign in to Sortyard")).toBeTruthy());
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
});

test("every request after a token sign-in carries the bearer token", async () => {
  const fn = mockApi();
  render(<App />);
  await screen.findByLabelText("API token");
  // Before it: the check for an identity-provider session cookie, and the sign-in options.
  const before = fn.mock.calls.length;
  await signIn();
  await screen.findByText("p1");
  const after = fn.mock.calls.slice(before);
  expect(after.length).toBeGreaterThanOrEqual(2);
  for (const [, init] of after)
    expect((init?.headers as Record<string, string>).Authorization).toBe("Bearer sy_secret");
});

test("a remembered project missing from the list is dropped", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  sessionStorage.setItem("sortyard.project", "gone");
  mockApi();
  render(<App />);
  await screen.findByText("p1");
  await waitFor(() => expect(sessionStorage.getItem("sortyard.project")).toBeNull());
  expect((screen.getByLabelText("Project") as HTMLSelectElement).value).toBe("");
});

test("a late 401 from a previous session does not sign out a new one with the same token", async () => {
  setToken("sy_secret");
  let release: (r: Response) => void = () => {};
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => (release = r))));
  const late = apiGet("/x").catch(() => {});
  clearSession();
  setToken("sy_secret");
  release(new Response("{}", { status: 401 }));
  await late;
  expect(getToken()).toBe("sy_secret");
});

const slow = () => vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {})));

test("a 503 on reload keeps the token and offers Retry and Sign out", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  mockApi(503);
  render(<App />);
  await screen.findByText("Sortyard is not answering.");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  mockApi();
  fireEvent.click(screen.getByText("Retry"));
  await screen.findByText("operator");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
});

test("a network error keeps the token; Sign out clears it", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("network"); }));
  render(<App />);
  await screen.findByText("Sortyard is not answering.");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  fireEvent.click(screen.getByText("Sign out"));
  await screen.findByText("Sign in to Sortyard");
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
});

test("a 401 for the current token signs out", async () => {
  sessionStorage.setItem("sortyard.token", "other");
  mockApi();
  render(<App />);
  await screen.findByText("Sign in to Sortyard");
  expect(sessionStorage.getItem("sortyard.token")).toBeNull();
});

test("a stale 401 does not sign out", async () => {
  setToken("old");
  let release: (r: Response) => void = () => {};
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => (release = r))));
  const late = apiGet("/x").catch(() => {});
  setToken("new");
  release(new Response("{}", { status: 401 }));
  await late;
  expect(getToken()).toBe("new");
});

test("a stale 401 on startup leaves the newer session", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  let release: (r: Response) => void = () => {};
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => (release = r))));
  render(<App />);
  setToken("newer");
  release(new Response("{}", { status: 401 }));
  await new Promise((r) => setTimeout(r, 20));
  expect(sessionStorage.getItem("sortyard.token")).toBe("newer");
  expect(screen.queryByText("Sign in to Sortyard")).toBeNull();
  expect(screen.getByText("Sign out")).toBeTruthy();
});

test("a stalled session check: Sign out at once, Retry after 10 s", async () => {
  vi.useFakeTimers();
  try {
    sessionStorage.setItem("sortyard.token", "sy_secret");
    slow();
    render(<App />);
    expect(screen.getByText("Sign out")).toBeTruthy();
    expect(screen.queryByText("Retry")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(9_000));
    expect(screen.queryByText("Retry")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(1_100));
    expect(screen.getByText("Retry")).toBeTruthy();
    fireEvent.click(screen.getByText("Sign out"));
    expect(sessionStorage.getItem("sortyard.token")).toBeNull();
    expect(screen.getByText("Sign in to Sortyard")).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

test("a fresh sign-in whose session check stalls shows Sign out and, after 10 s, Retry", async () => {
  mockApi();
  render(<App />);
  await screen.findByLabelText("API token");
  vi.useFakeTimers();
  try {
    slow();
    await signIn();
    expect(screen.getByText("Sign out")).toBeTruthy();
    expect(screen.queryByText("Retry")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(10_100));
    expect(screen.getByText("Retry")).toBeTruthy();
    fireEvent.click(screen.getByText("Sign out"));
    expect(screen.getByText("Sign in to Sortyard")).toBeTruthy();
    expect(sessionStorage.getItem("sortyard.token")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

test("a fresh sign-in answered 503 shows unavailable with Retry and Sign out", async () => {
  mockApi(503);
  render(<App />);
  await signIn();
  await screen.findByText("Sortyard is not answering.");
  expect(screen.getByText("Retry")).toBeTruthy();
  expect(screen.getByText("Sign out")).toBeTruthy();
  mockApi();
  fireEvent.click(screen.getByText("Retry"));
  await screen.findByText("operator");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
});

test("a session body that stalls after the headers ends as unavailable", async () => {
  vi.useFakeTimers();
  try {
    sessionStorage.setItem("sortyard.token", "sy_secret");
    vi.stubGlobal(
      "fetch",
      vi.fn(async (_u: string, init?: RequestInit) => ({
        ok: true,
        status: 200,
        json: () =>
          new Promise((_r, rej) =>
            init?.signal?.addEventListener("abort", () => rej(new TypeError("aborted"))),
          ),
      })),
    );
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(31_000));
    expect(screen.getByText("Sortyard is not answering.")).toBeTruthy();
    expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  } finally {
    vi.useRealTimers();
  }
});

test("a failed project list shows unavailable with Retry, keeping the token", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  mockApi(200, 503);
  render(<App />);
  await screen.findByText("Sortyard is not answering.");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  mockApi();
  fireEvent.click(within(screen.getByRole("banner")).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByText("Sortyard is not answering.")).toBeNull());
  expect(screen.getByText("p1")).toBeTruthy();
});

test("a fresh token survives a reload after a 503", async () => {
  mockApi(503);
  render(<App />);
  await signIn();
  await screen.findByText("Sortyard is not answering.");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
});

test("Retry after a stall waits its own 10 s", async () => {
  vi.useFakeTimers();
  try {
    sessionStorage.setItem("sortyard.token", "sy_secret");
    slow();
    render(<App />);
    await act(() => vi.advanceTimersByTimeAsync(10_100));
    fireEvent.click(screen.getByText("Retry"));
    expect(screen.queryByText("Retry")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(10_100));
    expect(screen.getByText("Retry")).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

test("following an internal link opens its view, and an unknown route is reported", async () => {
  // A view whose route takes /p/x1: the link must render it, not only leave the shell's status.
  const create = { version: "1.0", createSurface: { surfaceId: "page", catalogId: CATALOG_ID } };
  const components = {
    version: "1.0",
    updateComponents: { surfaceId: "page", components: [{ id: "root", component: "Heading", text: "Page view body", level: 1 }] },
  };
  const view = { id: "page", title: "Page", spec: { route: "/p/{page_id}", a2ui: [create, components], bindings: [] } };
  const f = mockApi();
  const inner = f.getMockImplementation()!;
  f.mockImplementation(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth === "Bearer sy_secret" && url === "/v1/workspaces/ws-1/views") return Response.json({ items: [view] });
    if (auth === "Bearer sy_secret" && url === "/v1/workspaces/ws-1/views/page") return Response.json(view);
    return inner(url, init);
  });
  render(<App />);
  await signIn();
  await screen.findByText("operator");
  window.location.hash = "#/p/x1";
  fireEvent(window, new HashChangeEvent("hashchange"));
  // The shell shows "Loading…", then the page "Loading view…", before the view itself: wait for
  // the view's own content, so the test fails if the view for /p/x1 is never rendered.
  expect((await screen.findByRole("heading", { name: "Page view body" })).textContent).toBe("Page view body");
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.getByRole("region", { name: "Page" }).id).toBe("view-page");
  window.location.hash = "#/q/x1";
  fireEvent(window, new HashChangeEvent("hashchange"));
  await waitFor(() => expect(screen.getByRole("status").textContent).toContain("There is no page at this address."));
  expect(screen.queryByRole("heading", { name: "Page view body" })).toBeNull();
  window.location.hash = "#/overview";
  fireEvent(window, new HashChangeEvent("hashchange"));
  expect(screen.queryByText("There is no page at this address.")).toBeNull();
  window.location.hash = "";
});

test("a malformed URL fragment shows the no-view state, not a blank page", async () => {
  const fn = mockApi();
  window.location.hash = "#/%E0%A4%A";
  render(<App />);
  await signIn();
  expect((await screen.findByRole("status")).textContent).toContain("There is no page at this address.");
  // A screen of its own: no frame around it, and none of the frame's reads.
  expect(screen.queryByRole("navigation", { name: "Main" })).toBeNull();
  expect(fn.mock.calls.filter(([url]) => String(url).startsWith("/v1/workspaces/"))).toEqual([]);
  window.location.hash = "";
});

test("going Home from a malformed fragment clears its no-view state", async () => {
  // The view list has not answered yet when the late hashchange below arrives.
  const f = mockApi();
  const inner = f.getMockImplementation()!;
  f.mockImplementation(async (url: string, init?: RequestInit) => (String(url).includes("/views") ? new Promise<Response>(() => {}) : inner(url, init)));
  window.location.hash = "#/overview/%";
  render(<App />);
  await signIn();
  await screen.findByRole("status");
  fireEvent.click(screen.getByRole("link", { name: "Go to Home" }));
  // A hashchange still queued from setting the fragment arrives after the choice.
  fireEvent(window, new HashChangeEvent("hashchange"));
  expect(screen.queryByText("There is no page at this address.")).toBeNull();
  expect(screen.getByRole("button", { name: "Home" }).getAttribute("aria-current")).toBe("page");
  window.location.hash = "";
});

test("a malformed fragment behind a recognised view prefix still shows the no-view state", async () => {
  mockApi();
  window.location.hash = "#/overview/%";
  render(<App />);
  await signIn();
  expect((await screen.findByRole("status")).textContent).toContain("There is no page at this address.");
  window.location.hash = "";
});

test("row-link segment boundaries survive: an escaped slash is not a separator", async () => {
  window.location.hash = "#/overview/a%2Fb/c";
  const one = routeFromHash();
  window.location.hash = "#/overview/a/b%2Fc";
  const two = routeFromHash();
  expect(one.segments).toEqual(["overview", "a/b", "c"]);
  expect(two.segments).toEqual(["overview", "a", "b/c"]);
  window.location.hash = "";
});

test("an item route opens an item-specific destination, ids with a slash included", async () => {
  mockApi();
  render(<App />);
  await signIn();
  await screen.findByText("operator");
  window.location.hash = "#/items/group%2FITEM-1";
  fireEvent(window, new HashChangeEvent("hashchange"));
  expect((await screen.findByRole("heading", { name: /Item group\/ITEM-1/ })).textContent).toContain("group/ITEM-1");
  expect(screen.queryByRole("status")).toBeNull();
  window.location.hash = "";
});

test("a Table row link under /overview keeps the Overview, not an item destination", async () => {
  mockApi();
  render(<App />);
  await signIn();
  await screen.findByText("operator");
  window.location.hash = "#/overview/p1";
  fireEvent(window, new HashChangeEvent("hashchange"));
  await waitFor(() => expect(screen.getByRole("region", { name: "Home" })).toBeTruthy());
  expect(screen.queryByRole("heading", { name: /Item p1/ })).toBeNull();
  expect(screen.queryByText("There is no page at this address.")).toBeNull();
  window.location.hash = "";
});

test("a bind link's fragment is never routed: no API GET holds its notification id", async () => {
  // A one-segment parameterized saved view (/{page_id}) whose binding puts the parameter in a GET's
  // path and another's query, and one whose route matches the bind link's own path: neither opens.
  const NID = "nid-secret-4f2a";
  const create = { version: "1.0", createSurface: { surfaceId: "page", catalogId: CATALOG_ID } };
  const components = {
    version: "1.0",
    updateComponents: { surfaceId: "page", components: [{ id: "root", component: "Heading", text: "Page view body", level: 1 }] },
  };
  const bindings = [
    { path: "/a", operation: "getDecision", params: { decision_id: "{page_id}" } },
    { path: "/b", operation: "getDrain", params: { probe: "{page_id}" } },
  ];
  const page = { id: "page", title: "Page", spec: { route: "/{page_id}", a2ui: [create, components], bindings } };
  const links = { id: "links", title: "Links", spec: { route: "/workspaces/{w}/notify/{n}", a2ui: [create, components], bindings } };
  const f = mockApi();
  const inner = f.getMockImplementation()!;
  f.mockImplementation(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth === "Bearer sy_secret" && url === "/v1/workspaces/ws-1/views") return Response.json({ items: [page, links] });
    if (auth === "Bearer sy_secret" && url === "/v1/workspaces/ws-1/views/page") return Response.json(page);
    if (auth === "Bearer sy_secret" && url === "/v1/workspaces/ws-1/views/links") return Response.json(links);
    return inner(url, init);
  });
  history.pushState(null, "", `/console/workspaces/ws-1/notify/links#${NID}`);
  try {
    render(<App />);
    await signIn();
    await screen.findByText("operator");
    await waitFor(() => expect(f.mock.calls.some(([u]) => String(u) === "/v1/workspaces/ws-1/views")).toBe(true));
    expect((await screen.findByRole("status")).textContent).toContain("confirms a notification address");
    // A late hashchange (the fragment as typed) changes nothing.
    fireEvent(window, new HashChangeEvent("hashchange"));
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(screen.queryByRole("heading", { name: "Page view body" })).toBeNull();
    expect(document.body.textContent).not.toContain(NID);
    for (const [url] of f.mock.calls) expect(String(url)).not.toContain(NID);
    expect(f.mock.calls.some(([u]) => String(u).includes("/views/"))).toBe(false);
  } finally {
    history.pushState(null, "", "/");
  }
});

// Every built-in view the package ships, as listViews answers them.
type View = { id: string; title: string; spec: { route: string; a2ui: { updateComponents?: { components: { component: string; text?: unknown }[] } }[] } };
const BUILTIN = Object.values(import.meta.glob<View>("../../../src/sortyard/console/views/*.json", { eager: true, import: "default" }));
// Three views a workspace saved: one that needs a run and a parameter every object inherits the name
// of, one whose route is the Inbox's plain address, and one whose route takes any two segments ending in home.
const saved = (id: string, title: string, route: string) => ({
  id,
  title,
  spec: {
    route,
    a2ui: [
      { version: "1.0", createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
      { version: "1.0", updateComponents: { surfaceId: "s", components: [{ id: "root", component: "Heading", text: `${title} body`, level: 1 }] } },
    ],
  },
});
const VIEWS: View[] = [...BUILTIN, saved("audit", "Audit", "/audit/{run_id}/{constructor}"), saved("mail", "Mail", "/inbox"), saved("section", "Section", "/{section}/home")];
// The first heading a view's own surface shows.
const headingOf = (v: View) =>
  v.spec.a2ui.flatMap((m) => m.updateComponents?.components ?? []).find((c) => c.component === "Heading" && typeof c.text === "string")!.text as string;

/** The console's real stylesheet, as a phone 390 px wide and 768 px high applies it (jsdom's own window is 1024 by 768 px). */
async function onAPhone(check: () => Promise<void>) {
  const style = document.createElement("style");
  // jsdom's width is fixed, so every length a media query compares it with moves by the difference
  // instead: each width condition, minimum, maximum or range, then answers as it does at 390 px. Any
  // other condition, a height above all, stays as it is: the phone is as high as jsdom's window (768 px).
  style.textContent = stylesheet.replace(/@media[^{]*/g, (query) =>
    query.replace(/\([^()]*\bwidth\b[^()]*\)/g, (condition) =>
      condition.replace(/([\d.]+)(rem|em|px)/g, (_, n, unit) => `${Number(n) * (unit === "px" ? 1 : 16) + window.innerWidth - 390}px`),
    ),
  );
  document.head.append(style);
  try {
    await check();
  } finally {
    style.remove();
  }
}

test("CASE 1-3: a phone's bottom bar has Home, Inbox with its count, Views and Settings; today's pages and old addresses open; the unknown and the unreachable say so", async () => {
  let role = "operator";
  let answerAsks = () => {};
  const asked = new Promise<void>((r) => (answerAsks = r));
  let p2Reads = 0;
  const ask = (id: string) => ({
    item_id: id, title: `Ask ${id}`, state: "escalated", reason: null, entered_at: "2026-12-20T14:02:00Z", asked: ["operator"], held: 0, held_ids: [],
    blockers: [], deadline: null, cause: "stuck", answers: ["direct"], acting: "person-must-answer",
  });
  const api = vi.fn(async (url: string) => {
    const path = String(url).replace("/v1/workspaces/ws-1", "");
    if (url === "/v1/session") return Response.json({ ...SESSION, role, on_behalf_of: { kind: "human", id: "Ada" } });
    if (path === "/views") return Response.json({ items: VIEWS });
    if (path === "/drain") return Response.json({ drained: true, started_at: "2026-12-20T14:02:00Z" });
    if (path === "/item-projects") return Response.json({ items: [{ project_id: "p1", counts: {} }, { project_id: "p2", counts: {} }] });
    const asks = /^\/projects\/(p1|p2)\/asks$/.exec(path);
    // The Inbox count needs every project's answer: p2's first comes late, and a later one never.
    if (asks?.[1] === "p2") await (p2Reads++ === 0 ? asked : new Promise(() => {}));
    if (asks) return Response.json({ asks: (asks[1] === "p1" ? ["a", "b"] : ["c"]).map(ask) });
    const view = VIEWS.find((v) => path === `/views/${v.id}`);
    return view ? Response.json(view) : Response.json({}, { status: 404 });
  });
  vi.stubGlobal("fetch", api);
  setToken("sy_secret");
  const load = (to: string) => {
    cleanup();
    api.mockClear(); // reads() are those of this load: unmounting may still send the last page's
    history.replaceState(null, "", to);
    render(<App />);
  };
  const at = async (to: string) => {
    load(to);
    return within(await screen.findByRole("navigation", { name: "Main" }));
  };
  const address = () => window.location.pathname + window.location.search;
  const reads = () => api.mock.calls.map(([url]) => url);
  const unknown = () => screen.queryByText("There is no page at this address.");
  try {
    // CASE 1: the bar's four entries at the bottom of the phone, and no count until it is known.
    const bar = await at("/console/");
    expect(screen.getByText("Break-glass session as operator, for Ada")).toBeTruthy();
    await screen.findByText(/Sortyard is drained/);
    await onAPhone(async () => {
      // Found by role, so only what the phone displays.
      const entries = bar.getAllByRole("button");
      expect(entries.map((b) => b.textContent?.trim())).toEqual(["Home", "Inbox", "Views", "Settings"]);
      // At the bottom, and not stretched up from there.
      const place = getComputedStyle(entries[0].closest("aside")!);
      expect([place.position, place.bottom, place.top || "auto", place.height || "auto"]).toEqual(["fixed", "0px", "auto", "auto"]);
      // Everything to tap in the frame is 44 px high, the time in the banner included.
      expect(document.querySelector("button time")).toBeTruthy();
      for (const tap of document.querySelectorAll("button, a, select, summary"))
        expect(getComputedStyle(tap).minHeight, tap.textContent ?? "").toBe("44px");
      // The frame reads again before the first count is in: that count still shows, on the phone.
      await waitFor(() => expect(p2Reads).toBe(1));
      const later = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 11_000);
      await act(async () => void document.dispatchEvent(new Event("visibilitychange")));
      later.mockRestore();
      await act(() => new Promise((r) => setTimeout(r, 20)));
      await act(async () => answerAsks());
      const inbox = await bar.findByRole("button", { name: "Inbox 3 waiting" });
      for (let e: Element | null = within(inbox).getByText("3"); e; e = e.parentElement) expect(`${getComputedStyle(e).display} ${getComputedStyle(e).visibility}`).not.toMatch(/none|hidden/);
      fireEvent.click(inbox);
      expect((await screen.findAllByRole("link", { name: /Ask [abc]/ })).length).toBe(3);
    });
    // The address alone names the screen: loaded again it is the Inbox, though a saved view has /inbox.
    expect(address()).toBe("/console/inbox");
    let nav = await at(address());
    expect(await screen.findByRole("heading", { name: "Inbox" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Mail body" })).toBeNull();
    // Nor does Home's own address take one of a saved view's.
    fireEvent.click(nav.getByRole("button", { name: "Home" }));
    await at(address());
    expect(await screen.findByRole("region", { name: "Home" })).toBeTruthy();
    await at("/console/-/home");
    expect(await screen.findByRole("heading", { name: "Section body" })).toBeTruthy();
    nav = await at("/console/inbox");

    // CASE 2: every view but those of an item is listed on the Views page, and shows its content from there.
    await screen.findByRole("option", { name: "p1" });
    fireEvent.change(screen.getByLabelText("Project"), { target: { value: "p1" } });
    for (const v of VIEWS.filter((b) => !b.spec.route.includes("{item_id}"))) {
      fireEvent.click(nav.getByRole("button", { name: "Views" }));
      fireEvent.click(within(screen.getByRole("region", { name: "Classic views" })).getByRole("button", { name: v.title }));
      const shown = within(screen.getByRole("region", { name: v.title }));
      if (v.id === "section") {
        fireEvent.change(await shown.findByLabelText("Section"), { target: { value: "-" } });
        fireEvent.click(shown.getByRole("button", { name: "Open" }));
      }
      if (v.id === "audit") {
        fireEvent.change(await shown.findByLabelText("Run id"), { target: { value: "run/1" } });
        fireEvent.change(shown.getByLabelText("Constructor"), { target: { value: "c1" } });
        fireEvent.click(shown.getByRole("button", { name: "Open" }));
        expect(address()).toBe("/console/v/audit/run%2F1/c1");
      }
      expect(await shown.findByRole("heading", { name: headingOf(v) }), v.id).toBeTruthy();
    }
    // Notifications is a person's own: a break-glass token is not offered it, their cookie session is.
    fireEvent.click(nav.getByRole("button", { name: "Settings" }));
    expect(within(screen.getByRole("navigation", { name: "Settings" })).queryByRole("button", { name: "Notifications" })).toBeNull();
    clearSession();
    await at(address());
    const pages = { Providers: "providers", Subscriptions: "subscriptions", "API keys": "api-keys", Workflows: "workflows", Notifications: "notifications", Access: "access", Usage: "usage", Me: "me" };
    for (const [name, id] of Object.entries(pages)) {
      fireEvent.click(within(screen.getByRole("navigation", { name: "Settings" })).getByRole("button", { name }));
      // Loading its address again shows the same page, as does the plain address.
      for (const place of [address(), `/console/settings/${id}`]) {
        await at(place);
        expect(within(await screen.findByRole("navigation", { name: "Settings" })).getByRole("button", { name }).getAttribute("aria-current")).toBe("page");
      }
    }
    for (const [old, region] of [
      ["/console/#/overview", "Home"],
      ["/console/#/settings", "Settings"],
      ["/console/decisions", "Decisions"],
      ["/console/#/v/runs/p1", "Runs"],
      ["/console/board/p1", "Board"],
      ["/console/items/item-1?tab=runs", "Item"],
    ]) {
      await at(old);
      expect(await screen.findByRole("region", { name: region }), old).toBeTruthy();
      expect(unknown(), old).toBeNull();
    }

    setToken("sy_secret");

    // CASE 3: an unknown address leads to Home and to the last page as it was, from a screen without
    // the frame and its reads; an API that is down says so.
    load("/console/settings/nothing");
    expect(await screen.findByText("There is no page at this address.")).toBeTruthy();
    expect(screen.queryByRole("navigation")).toBeNull();
    expect(reads()).toEqual(["/v1/session", "/v1/workspaces/ws-1/views"]);
    expect(screen.getByRole("link", { name: "Go to Home" })).toBeTruthy();
    fireEvent.click(screen.getByRole("link", { name: "Go to the last page you visited" }));
    expect(address()).toBe("/console/items/item-1?tab=runs");
    expect(unknown()).toBeNull();
    // A role the API refuses these reads is offered only what it can open, and nothing is read for it.
    role = "filer";
    const filer = await at("/console/");
    expect(filer.getAllByRole("button").map((b) => b.textContent?.trim())).toEqual(["Home", "Settings"]);
    fireEvent.click(filer.getByRole("button", { name: "Settings" }));
    expect(within(screen.getByRole("navigation", { name: "Settings" })).getAllByRole("button").map((b) => b.textContent)).toEqual(["Me"]);
    expect(reads()).toEqual(["/v1/session"]);
    // An unknown address is unknown to it too; a page it may not open says that instead.
    load("/console/not-a-console-page");
    expect(await screen.findByText("There is no page at this address.")).toBeTruthy();
    expect(screen.queryByRole("navigation")).toBeNull();
    expect(screen.getByRole("link", { name: "Go to Home" })).toBeTruthy();
    // Every shipped view's own route is such a page, as its canonical address is (an item's own page and
    // Home, which `overview/...` opens, are not refused).
    const shipped = BUILTIN.map((v) => `/console${v.spec.route.replace(/\{\w+\}/g, "p1")}`).filter((to) => !["/console/items/p1", "/console/overview/p1"].includes(to));
    expect(shipped).toContain("/console/board/p1");
    for (const refused of ["/console/inbox", "/console/v/board/p1", ...shipped]) {
      await at(refused);
      expect(screen.getByRole("alert").textContent, refused).toBe("Your role does not open this page.");
    }
    cleanup();
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({}, { status: 503 })));
    render(<App />);
    expect(await screen.findByText("Sortyard is not answering.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
    expect(getToken()).toBe("sy_secret");
  } finally {
    history.replaceState(null, "", "/");
  }
}, 30_000);
