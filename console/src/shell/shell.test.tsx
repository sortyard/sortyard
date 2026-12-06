import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";

const SESSION = { workspace_id: "ws-1", role: "operator", project_id: null, expires_at: "x" };
const BUILTIN_BOARD = { id: "board", title: "Board", builtin: true, spec: { route: "/board/{project_id}", messages: [], bindings: [] } };
const VIEWS = () => new Response(JSON.stringify({ items: [BUILTIN_BOARD] }), { status: 200 });

function mockApi(sessionStatus = 200, projectsStatus = 200) {
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: sessionStatus });
    if (url.endsWith("/item-projects"))
      return new Response(JSON.stringify({ items: [{ project_id: "p1", counts: {} }] }), {
        status: projectsStatus,
      });
    if (url.endsWith("/views")) return VIEWS();
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  // A route left by an earlier test (a board) would pick its project.
  history.replaceState(null, "", "/console/");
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
  // Picking a project opens its board, the console's home once a project is picked.
  expect(window.location.pathname).toBe("/console/v/board/p1");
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

test("a board URL for an unlisted (empty) project stays on its board, the picker naming it", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  history.replaceState(null, "", "/console/v/board/proj-b");
  mockApi();
  render(<App />);
  await screen.findByText("p1");
  await waitFor(() => expect(sessionStorage.getItem("sortyard.project")).toBe("proj-b"));
  expect(window.location.pathname).toBe("/console/v/board/proj-b");
  expect((screen.getByLabelText("Project") as HTMLSelectElement).value).toBe("proj-b");
});

test("a project id the API refuses in a path opens its board as the fragment route", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  const fn = vi.fn(async (url: string) => {
    if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
    if (url.endsWith("/item-projects"))
      return new Response(JSON.stringify({ items: [{ project_id: "team/../project", counts: {} }] }), { status: 200 });
    if (url.endsWith("/views")) return VIEWS();
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  render(<App />);
  await screen.findByText("team/../project");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "team/../project" } });
  expect(window.location.pathname).toBe("/console/");
  expect(window.location.hash).toBe("#/v/board/team%2F..%2Fproject");
  expect(sessionStorage.getItem("sortyard.project")).toBe("team/../project");
});

function mockRefusedProject() {
  const board = { id: "board", title: "Board", builtin: true, spec: { route: "/board/{project_id}", messages: [], bindings: [] } };
  const fn = vi.fn(async (url: string) => {
    if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
    if (url.endsWith("/item-projects"))
      return new Response(JSON.stringify({ items: [{ project_id: "team/../project", counts: {} }] }), { status: 200 });
    if (url.endsWith("/views")) return new Response(JSON.stringify({ items: [board] }), { status: 200 });
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

test("the remembered board of a refused-in-path project keeps the query before its fragment", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  sessionStorage.setItem("sortyard.project", "team/../project");
  history.replaceState(null, "", "/console/?source=link");
  mockRefusedProject();
  render(<App />);
  await waitFor(() => expect(window.location.hash).toBe("#/v/board/team%2F..%2Fproject"));
  expect(window.location.pathname).toBe("/console/");
  expect(window.location.search).toBe("?source=link");
  expect(sessionStorage.getItem("sortyard.project")).toBe("team/../project");
  expect((screen.getByLabelText("Project") as HTMLSelectElement).value).toBe("team/../project");
});

test("the sidebar Board of a refused-in-path project is the fragment route", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  mockRefusedProject();
  render(<App />);
  await screen.findByText("team/../project");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "team/../project" } });
  fireEvent.click(screen.getByRole("button", { name: "Overview" }));
  fireEvent.click(await screen.findByRole("button", { name: "Board" }));
  expect(window.location.pathname).toBe("/console/");
  expect(window.location.hash).toBe("#/v/board/team%2F..%2Fproject");
});

test("returning to the console root with a project picked opens its board", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  sessionStorage.setItem("sortyard.project", "p1");
  mockApi();
  render(<App />);
  await screen.findByText("p1");
  await waitFor(() => expect(window.location.pathname).toBe("/console/v/board/p1"));
  expect((screen.getByLabelText("Project") as HTMLSelectElement).value).toBe("p1");
});

test("Back between two boards moves the picker; All projects leaves the board", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  const fn = vi.fn(async (url: string) => {
    if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
    if (url.endsWith("/item-projects"))
      return new Response(
        JSON.stringify({ items: [{ project_id: "a", counts: {} }, { project_id: "b", counts: {} }] }),
        { status: 200 },
      );
    if (url.endsWith("/views")) return VIEWS();
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  render(<App />);
  await screen.findByText("b");
  const picker = () => screen.getByLabelText("Project") as HTMLSelectElement;
  fireEvent.change(picker(), { target: { value: "a" } });
  fireEvent.change(picker(), { target: { value: "b" } });
  expect(window.location.pathname).toBe("/console/v/board/b");
  history.replaceState(null, "", "/console/v/board/a");
  act(() => {
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await waitFor(() => expect(picker().value).toBe("a"));
  expect(sessionStorage.getItem("sortyard.project")).toBe("a");
  fireEvent.change(picker(), { target: { value: "" } });
  expect(window.location.pathname).toBe("/console/");
  expect(sessionStorage.getItem("sortyard.project")).toBeNull();
});

test("a late 401 from a previous session does not sign out a new one with the same token", async () => {
  const { apiGet, setToken, clearSession, getToken } = await import("./session");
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
  const { apiGet, setToken, getToken } = await import("./session");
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
  const { setToken } = await import("./session");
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
  mockApi();
  render(<App />);
  await signIn();
  await screen.findByText("operator");
  window.location.hash = "#/p/x1";
  fireEvent(window, new HashChangeEvent("hashchange"));
  expect((await screen.findByRole("status")).textContent).toContain("/p/x1");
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
  const { routeFromHash } = await import("./Shell");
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

function mockViews(role: string, views: unknown[]) {
  const fn = vi.fn(async (url: string) => {
    if (url === "/v1/session") return new Response(JSON.stringify({ ...SESSION, role }), { status: 200 });
    if (url.endsWith("/item-projects"))
      return new Response(JSON.stringify({ items: [{ project_id: "proj-a", counts: {} }] }), { status: 200 });
    if (url.endsWith("/views")) return new Response(JSON.stringify({ items: views }), { status: 200 });
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

test("a stored board routed elsewhere is not opened as the project's board; the screen stays", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  const board = { id: "board", title: "Board", builtin: false, spec: { route: "/items/{item_id}", messages: [], bindings: [] } };
  mockViews("operator", [board]);
  render(<App />);
  await screen.findByText("proj-a");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "proj-a" } });
  expect(sessionStorage.getItem("sortyard.project")).toBe("proj-a");
  expect(window.location.pathname).toBe("/console/");
  expect(window.location.hash).toBe("");
});

test("a project picked before the views are listed waits for them: a stored board routed elsewhere is not opened", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  const board = { id: "board", title: "Board", builtin: false, spec: { route: "/items/{item_id}", messages: [], bindings: [] } };
  let release: () => void = () => {};
  const listed = new Promise<void>((r) => (release = r));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
      if (url.endsWith("/item-projects"))
        return new Response(JSON.stringify({ items: [{ project_id: "proj-a", counts: {} }] }), { status: 200 });
      if (url.endsWith("/views")) {
        await listed;
        return new Response(JSON.stringify({ items: [board] }), { status: 200 });
      }
      return new Response("{}", { status: 404 });
    }),
  );
  render(<App />);
  await screen.findByText("proj-a");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "proj-a" } });
  expect(window.location.pathname).toBe("/console/");
  await act(async () => release());
  await act(async () => {});
  expect(sessionStorage.getItem("sortyard.project")).toBe("proj-a");
  expect(window.location.pathname).toBe("/console/");
  expect(window.location.hash).toBe("");
});

test("a project picked before the views are listed opens its board once they are", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  let release: () => void = () => {};
  const listed = new Promise<void>((r) => (release = r));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
      if (url.endsWith("/item-projects"))
        return new Response(JSON.stringify({ items: [{ project_id: "proj-a", counts: {} }] }), { status: 200 });
      if (url.endsWith("/views")) {
        await listed;
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      return new Response("{}", { status: 404 });
    }),
  );
  render(<App />);
  await screen.findByText("proj-a");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "proj-a" } });
  await act(async () => release());
  await waitFor(() => expect(window.location.pathname).toBe("/console/v/board/proj-a"));
});

test("a project picked before the views are listed does not replace a screen opened since", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  let release: () => void = () => {};
  const listed = new Promise<void>((r) => (release = r));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
      if (url.endsWith("/item-projects"))
        return new Response(JSON.stringify({ items: [{ project_id: "proj-a", counts: {} }] }), { status: 200 });
      if (url.endsWith("/views")) {
        await listed;
        return new Response(JSON.stringify({ items: [] }), { status: 200 });
      }
      return new Response("{}", { status: 404 });
    }),
  );
  render(<App />);
  await screen.findByText("proj-a");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "proj-a" } });
  fireEvent.click(screen.getByRole("button", { name: "Settings" }));
  await act(async () => release());
  await act(async () => {});
  expect(window.location.pathname).toBe("/console/");
  expect(screen.getByRole("button", { name: "Settings" }).getAttribute("aria-current")).toBe("page");
});

test("a canonical board URL does not pick a project until the views say board takes one", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  sessionStorage.setItem("sortyard.project", "proj-a");
  history.replaceState(null, "", "/console/v/board/item-1");
  const board = { id: "board", title: "Board", builtin: false, spec: { route: "/items/{item_id}", messages: [], bindings: [] } };
  let release: () => void = () => {};
  const listed = new Promise<void>((r) => (release = r));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
      if (url.endsWith("/item-projects"))
        return new Response(JSON.stringify({ items: [{ project_id: "proj-a", counts: {} }] }), { status: 200 });
      if (url.endsWith("/views")) {
        await listed;
        return new Response(JSON.stringify({ items: [board] }), { status: 200 });
      }
      return new Response("{}", { status: 404 });
    }),
  );
  render(<App />);
  await screen.findByText("proj-a");
  expect(sessionStorage.getItem("sortyard.project")).toBe("proj-a");
  await act(async () => release());
  await act(async () => {});
  expect(sessionStorage.getItem("sortyard.project")).toBe("proj-a");
  expect((screen.getByLabelText("Project") as HTMLSelectElement).value).toBe("proj-a");
});

test("a role getView refuses keeps its screen when it picks a project, and on return", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  for (const role of ["conductor", "grooming-agent"]) {
    mockViews(role, []);
    render(<App />);
    await screen.findByText("proj-a");
    fireEvent.change(screen.getByLabelText("Project"), { target: { value: "proj-a" } });
    expect(sessionStorage.getItem("sortyard.project")).toBe("proj-a");
    expect(window.location.pathname).toBe("/console/");
    cleanup();
    // The remembered project does not send the console root to a board either.
    render(<App />);
    await screen.findByText("proj-a");
    await act(async () => {});
    expect(window.location.pathname).toBe("/console/");
    cleanup();
    sessionStorage.removeItem("sortyard.project");
  }
});

test("a failed view list opens no board: a workspace's own board may read another parameter", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  const replaced = { id: "board", title: "Board", builtin: false, spec: { route: "/items/{item_id}", messages: [], bindings: [] } };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
      if (url.endsWith("/item-projects"))
        return new Response(JSON.stringify({ items: [{ project_id: "proj-a", counts: {} }] }), { status: 200 });
      if (url.endsWith("/views")) return new Response("{}", { status: 503 });
      if (url.endsWith("/views/board")) return new Response(JSON.stringify(replaced), { status: 200 });
      return new Response("{}", { status: 404 });
    }),
  );
  render(<App />);
  await screen.findByText("Views could not be listed.");
  await screen.findByText("proj-a");
  fireEvent.change(screen.getByLabelText("Project"), { target: { value: "proj-a" } });
  expect(sessionStorage.getItem("sortyard.project")).toBe("proj-a");
  expect(window.location.pathname).toBe("/console/");
  expect(window.location.hash).toBe("");
});

test("a failed view list does not read the item a workspace's own board opens as the picked project", async () => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  history.replaceState(null, "", "/console/v/board/sy-1");
  const replaced = { id: "board", title: "Board", builtin: false, spec: { route: "/items/{item_id}", messages: [], bindings: [] } };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === "/v1/session") return new Response(JSON.stringify(SESSION), { status: 200 });
      if (url.endsWith("/item-projects"))
        return new Response(JSON.stringify({ items: [{ project_id: "proj-a", counts: {} }] }), { status: 200 });
      if (url.endsWith("/views")) return new Response("{}", { status: 503 });
      if (url.endsWith("/views/board")) return new Response(JSON.stringify(replaced), { status: 200 });
      return new Response("{}", { status: 404 });
    }),
  );
  render(<App />);
  await screen.findByText("Views could not be listed.");
  await screen.findByText("proj-a");
  expect(sessionStorage.getItem("sortyard.project")).toBeNull();
});
