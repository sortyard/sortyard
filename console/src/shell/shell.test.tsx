import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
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
  await screen.findByText("Sortyard is unavailable");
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
  await screen.findByText("Sortyard is unavailable");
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
  await screen.findByText("Sortyard is unavailable");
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
    expect(screen.getByText("Sortyard is unavailable")).toBeTruthy();
    expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  } finally {
    vi.useRealTimers();
  }
});

test("a failed project list shows unavailable with Retry, keeping the token", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  mockApi(200, 503);
  render(<App />);
  await screen.findByText("Sortyard is unavailable.");
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  mockApi();
  fireEvent.click(screen.getByText("Retry"));
  await waitFor(() => expect(screen.queryByText("Sortyard is unavailable.")).toBeNull());
  expect(screen.getByText("p1")).toBeTruthy();
});

test("a fresh token survives a reload after a 503", async () => {
  mockApi(503);
  render(<App />);
  await signIn();
  await screen.findByText("Sortyard is unavailable");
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
  await waitFor(() => expect(screen.getByRole("status").textContent).toContain("No view at /q/x1"));
  expect(screen.queryByRole("heading", { name: "Page view body" })).toBeNull();
  window.location.hash = "#/overview";
  fireEvent(window, new HashChangeEvent("hashchange"));
  expect(screen.queryByRole("status")).toBeNull();
  window.location.hash = "";
});

test("a malformed URL fragment shows the no-view state, not a blank page", async () => {
  mockApi();
  window.location.hash = "#/%E0%A4%A";
  render(<App />);
  await signIn();
  await screen.findByText("operator");
  expect((await screen.findByRole("status")).textContent).toContain("No view at");
  expect(screen.getByRole("navigation")).toBeTruthy();
  window.location.hash = "";
});

test("choosing a view clears a malformed fragment's no-view state", async () => {
  // The view list has not answered yet when the late hashchange below arrives.
  const f = mockApi();
  const inner = f.getMockImplementation()!;
  f.mockImplementation(async (url: string, init?: RequestInit) => (String(url).includes("/views") ? new Promise<Response>(() => {}) : inner(url, init)));
  window.location.hash = "#/overview/%";
  render(<App />);
  await signIn();
  await screen.findByRole("status");
  expect(screen.getByRole("button", { name: "Overview" }).getAttribute("aria-current")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Overview" }));
  // A hashchange still queued from setting the fragment arrives after the choice.
  fireEvent(window, new HashChangeEvent("hashchange"));
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.getByRole("button", { name: "Overview" }).getAttribute("aria-current")).toBe("page");
  window.location.hash = "";
});

test("a malformed fragment behind a recognised view prefix still shows the no-view state", async () => {
  mockApi();
  window.location.hash = "#/overview/%";
  render(<App />);
  await signIn();
  await screen.findByText("operator");
  expect((await screen.findByRole("status")).textContent).toContain("No view at");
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
  await waitFor(() => expect(screen.getByRole("region", { name: "Overview" })).toBeTruthy());
  expect(screen.queryByRole("heading", { name: /Item p1/ })).toBeNull();
  expect(screen.queryByRole("status")).toBeNull();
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
