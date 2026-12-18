// The view runtime (owner intent I96): a view's bindings are read with the session token and the
// route parameters, fill the data model, refresh, and a failed one shows in place; a view naming a
// component outside the catalog is refused before anything renders or is read.
import { StrictMode } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../App";
import { CATALOG_ID } from "../catalog/registry";
import openapi from "../../../spec/openapi.json";
import operations from "./get-operations.json";
import PICKUP from "../../../src/sortyard/console/views/pickup.json";
import RUNS from "../../../src/sortyard/console/views/runs.json";
import REQUESTS from "../../../src/sortyard/console/views/requests.json";
import CHAINS from "../../../src/sortyard/console/views/chains.json";
import DELIVERY from "../../../src/sortyard/console/views/delivery.json";
import OVERVIEW from "../../../src/sortyard/console/views/overview.json";
import ITEM from "../../../src/sortyard/console/views/item.json";
import ITEM_FIXTURE from "./item-view.fixture.json";
import EVALS from "../../../src/sortyard/console/views/evals.json";
import EVALS_FIXTURE from "./evals-view.fixture.json";
import DECISIONS from "../../../src/sortyard/console/views/decisions.json";
import PROJECT_DECISIONS from "../../../src/sortyard/console/views/project-decisions.json";
import ITEM_DECISIONS from "../../../src/sortyard/console/views/item-decisions.json";
import DECISIONS_FIXTURE from "./decisions-view.fixture.json";
import { BindingError, bindingUrl, consoleSegments, refreshMs, viewErrors, viewTarget } from "./runtime";
import { ViewPage } from "./ViewPage";
import throughputView from "../../../src/sortyard/console/views/throughput.json";

const create = { version: "1.0", createSurface: { surfaceId: "project", catalogId: CATALOG_ID } };
const components = (extra: unknown[] = []) => ({
  version: "1.0",
  updateComponents: {
    surfaceId: "project",
    components: [
      { id: "root", component: "Column", children: ["title", "open", "count", ...extra.map((c) => (c as { id: string }).id)] },
      { id: "title", component: "Heading", text: "Items", level: 1 },
      { id: "open", component: "Table", rows: { "@path": "/items/items" }, columns: [{ key: "title", header: "Title", kind: "text" }] },
      { id: "count", component: "Stat", label: "Projects", value: { "@path": "/projects/total" } },
      ...extra,
    ],
  },
});
const VIEW = {
  id: "project",
  title: "Project",
  builtin: true,
  spec: {
    route: "/projects/{project_id}",
    a2ui: [create, components()],
    bindings: [
      { path: "/items", operation: "listItems", params: { project_id: "{project_id}", limit: 10 }, refresh_seconds: 1 },
      { path: "/projects", operation: "listItemProjects" },
    ],
  },
};

/** A view as listViews and getView serve it: a complete ConsoleView of spec/openapi.json (id,
 * title, route, spec, version, builtin, created_by, updated_at all required); a built-in view's
 * version, created_by and updated_at are null and its route is its spec's. */
type ViewLike = { id: string; spec: { route: string }; [k: string]: unknown };
function served<V extends ViewLike>(v: V) {
  return { version: null, created_by: null, updated_at: null, ...v, route: v.spec.route };
}
const VIEW_KEYS = ["builtin", "created_by", "id", "route", "spec", "title", "updated_at", "version"];

type Handler = (url: string) => Response | Promise<Response> | undefined;
/** The fake API for a view: listViews lists it, and getView answers it only at its own id (any
 * other id is 404, as the API answers an unknown view), complete as served. */
function mockApi(rawView: ViewLike, handler: Handler = () => undefined) {
  const view = served(rawView);
  let n = 0;
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    const own = handler(url);
    if (own) return own;
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", project_id: null, expires_at: "x" });
    if (url === "/v1/workspaces/ws-1/views") return Response.json({ items: [view] });
    if (url === `/v1/workspaces/ws-1/views/${encodeURIComponent(view.id)}`) return Response.json(view);
    if (url === "/v1/workspaces/ws-1/item-projects") return Response.json({ items: [], total: 3 });
    if (url.startsWith("/v1/workspaces/ws-1/projects/p%201/items")) return Response.json({ items: [{ title: `answer ${++n}` }] });
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}
const urls = (fn: ReturnType<typeof mockApi>) => fn.mock.calls.map(([u]) => String(u));
const itemReads = (fn: ReturnType<typeof mockApi>) => urls(fn).filter((u) => u.includes("/items?")).length;

beforeEach(() => {
  sessionStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
  history.replaceState(null, "", "/");
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

describe("a view's bindings", () => {
  test("are read with the token and route params, fill the data model, and refresh while visible", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const fn = mockApi(VIEW);
    render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    expect(await screen.findByText("answer 1")).toBeTruthy();
    expect(await screen.findByText("3")).toBeTruthy();
    expect(urls(fn)).toEqual([
      "/v1/workspaces/ws-1/views/project",
      "/v1/workspaces/ws-1/projects/p%201/items?limit=10",
      "/v1/workspaces/ws-1/item-projects",
    ]);
    for (const [, init] of fn.mock.calls) {
      expect((init?.headers as Record<string, string>).Authorization).toBe("Bearer sy_secret");
      expect(init?.method ?? "GET").toBe("GET"); // the runtime never writes
      expect(init?.body).toBeUndefined();
    }
    // refresh_seconds 1 is read as the 5 s minimum; the binding without one is never read again.
    await act(async () => void vi.advanceTimersByTime(4999));
    expect(itemReads(fn)).toBe(1);
    await act(async () => void vi.advanceTimersByTime(1));
    expect(await screen.findByText("answer 2")).toBeTruthy();
    expect(urls(fn).filter((u) => u.endsWith("/item-projects"))).toHaveLength(1);
    // A hidden page reads nothing; coming back reads at once.
    const hidden = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    await act(async () => void vi.advanceTimersByTime(20000));
    expect(itemReads(fn)).toBe(2);
    hidden.mockReturnValue("visible");
    await act(async () => void document.dispatchEvent(new Event("visibilitychange")));
    expect(await screen.findByText("answer 3")).toBeTruthy();
    // The read on coming back starts a new period: the next one is a full period later.
    await act(async () => void vi.advanceTimersByTime(4999));
    expect(itemReads(fn)).toBe(3);
    await act(async () => void vi.advanceTimersByTime(1));
    expect(itemReads(fn)).toBe(4);
    // A brief switch away and back before a period ends reads nothing extra.
    hidden.mockReturnValue("hidden");
    await act(async () => void vi.advanceTimersByTime(1000));
    hidden.mockReturnValue("visible");
    await act(async () => void document.dispatchEvent(new Event("visibilitychange")));
    expect(itemReads(fn)).toBe(4);
    await act(async () => void vi.advanceTimersByTime(3999));
    expect(itemReads(fn)).toBe(4);
    await act(async () => void vi.advanceTimersByTime(1));
    expect(itemReads(fn)).toBe(5);
  });

  test("a failed binding shows its error in place; the other bindings still render", async () => {
    mockApi(VIEW, (u) =>
      u.endsWith("/item-projects") ? Response.json({ detail: "projects are down" }, { status: 503 }) : undefined,
    );
    render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    expect(await screen.findByText("answer 1")).toBeTruthy();
    const alert = await screen.findByRole("alert");
    expect(alert.getAttribute("data-binding")).toBe("/projects");
    expect(alert.textContent).toContain("listItemProjects");
    expect(alert.textContent).toContain("HTTP 503: projects are down");
    expect(screen.getByText("Items")).toBeTruthy();
  });

  test("a binding naming no GET operation, or a route parameter the page lacks, is never called", async () => {
    const view = {
      ...VIEW,
      spec: {
        ...VIEW.spec,
        bindings: [
          { path: "/items", operation: "listItems", params: { project_id: "{project_id}" } },
          { path: "/projects", operation: "createItem" },
        ],
      },
    };
    const fn = mockApi(view);
    render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: {} }} />);
    await waitFor(() => expect(screen.getAllByRole("alert")).toHaveLength(2));
    expect(screen.getByText(/the route has no parameter project_id/)).toBeTruthy();
    expect(screen.getByText(/createItem is not an operation the console can read/)).toBeTruthy();
    expect(urls(fn)).toEqual(["/v1/workspaces/ws-1/views/project"]);
  });

  test("the route /console/v/<view_id>/<params> and the view's own route open it; the nav lists views", async () => {
    const fn = mockApi(VIEW);
    history.replaceState(null, "", "/console/v/project/p%201");
    render(<App />);
    expect(await screen.findByText("answer 1")).toBeTruthy();
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).getByText("Project").getAttribute("aria-current")).toBe("page");
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/views");
    cleanup();
    history.replaceState(null, "", "/console/projects/p%201");
    render(<App />);
    expect(await screen.findByText("answer 2")).toBeTruthy();
  });

  test("a nav entry carries the picked project into its route; a saved route beats a fixed screen's prefix", async () => {
    const settingsView = { id: "history", title: "History", spec: { route: "/settings/history", a2ui: [create, components()], bindings: [] } };
    const fn = mockApi(VIEW, (u) =>
      u.endsWith("/item-projects")
        ? Response.json({ items: [{ project_id: "p 1", count: 1 }], total: 3 })
        : u === "/v1/workspaces/ws-1/views"
          ? Response.json({ items: [VIEW, settingsView] })
          : u === "/v1/workspaces/ws-1/views/history"
            ? Response.json(settingsView)
            : undefined,
    );
    history.replaceState(null, "", "/console/");
    render(<App />);
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const entry = await within(nav).findByText("Project");
    expect((entry as HTMLButtonElement).disabled).toBe(true); // no project picked: no project_id
    sessionStorage.setItem("sortyard.project", "p 1");
    cleanup();
    render(<App />);
    const again = await within(await screen.findByRole("navigation", { name: "Main" })).findByText("Project");
    await waitFor(() => expect((again as HTMLButtonElement).disabled).toBe(false));
    await act(async () => void (again as HTMLButtonElement).click());
    expect(window.location.pathname).toBe("/console/v/project/p%201");
    expect(await screen.findByText("answer 1")).toBeTruthy();
    cleanup();
    history.replaceState(null, "", "/console/settings/history");
    render(<App />);
    await waitFor(() => expect(urls(fn)).toContain("/v1/workspaces/ws-1/views/history"));
  });

  test("a saved route beats a fixed screen but never /v/<id>; a saved view at / leaves the fixed screens reachable", async () => {
    const at = (id: string, route: string) => ({ id, title: id, spec: { route, a2ui: [create, components()], bindings: [] } });
    const saved = [at("mysettings", "/settings"), at("vboard", "/v/board"), at("board", "/board"), at("home", "/")];
    const fn = mockApi(VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views") return Response.json({ items: saved });
      const hit = saved.find((v) => u === `/v1/workspaces/ws-1/views/${v.id}`);
      return hit ? Response.json(hit) : undefined;
    });
    history.replaceState(null, "", "/console/settings");
    render(<App />);
    await waitFor(() => expect(urls(fn)).toContain("/v1/workspaces/ws-1/views/mysettings"));
    cleanup();
    history.replaceState(null, "", "/console/v/board");
    render(<App />);
    // /v/<view_id> is the path the navigation gives every view: a saved route never takes it.
    await waitFor(() => expect(urls(fn)).toContain("/v1/workspaces/ws-1/views/board"));
    expect(urls(fn)).not.toContain("/v1/workspaces/ws-1/views/vboard");
    cleanup();
    history.replaceState(null, "", "/console/");
    render(<App />);
    await waitFor(() => expect(urls(fn)).toContain("/v1/workspaces/ws-1/views/home"));
    const nav = await screen.findByRole("navigation", { name: "Main" });
    await act(async () => void (within(nav).getByText("Overview") as HTMLButtonElement).click());
    expect(within(nav).getByText("Overview").getAttribute("aria-current")).toBe("page");
    expect(document.getElementById("view-home")).toBeNull();
  });

  test("/console/v/<view_id> opens its view while the navigation's list is still loading", async () => {
    const fn = mockApi(VIEW, (u) => (u === "/v1/workspaces/ws-1/views" ? (new Promise<Response>(() => {}) as never) : undefined));
    history.replaceState(null, "", "/console/v/project/p%201");
    render(<App />);
    expect(await screen.findByText("answer 1")).toBeTruthy();
  });

  test("Back and Forward restore a fixed screen chosen while a saved view is at /", async () => {
    const at = (id: string, route: string) => ({ id, title: id, spec: { route, a2ui: [create, components()], bindings: [] } });
    const saved = [at("board", "/board"), at("home", "/")];
    const fn = mockApi(VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views") return Response.json({ items: saved });
      const hit = saved.find((v) => u === `/v1/workspaces/ws-1/views/${v.id}`);
      return hit ? Response.json(hit) : undefined;
    });
    history.replaceState(null, "", "/console/board");
    render(<App />);
    await waitFor(() => expect(urls(fn)).toContain("/v1/workspaces/ws-1/views/board"));
    const nav = await screen.findByRole("navigation", { name: "Main" });
    await act(async () => void (within(nav).getByText("Settings") as HTMLButtonElement).click());
    expect(within(nav).getByText("Settings").getAttribute("aria-current")).toBe("page");
    await act(async () => {
      history.back();
      await new Promise((r) => setTimeout(r, 20));
    });
    await waitFor(() => expect(window.location.pathname).toBe("/console/board"));
    await act(async () => {
      history.forward();
      await new Promise((r) => setTimeout(r, 20));
    });
    await waitFor(() => expect(window.location.pathname).toBe("/console/"));
    await waitFor(() => expect(within(nav).getByText("Settings").getAttribute("aria-current")).toBe("page"));
    expect(urls(fn)).not.toContain("/v1/workspaces/ws-1/views/home");
  });

  test("switching views never shows the previous view under the new route", async () => {
    const other = { id: "other", title: "Other", spec: { route: "/other", a2ui: [create, components()], bindings: [] } };
    let release: (() => void) | undefined;
    mockApi(VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views") return Response.json({ items: [VIEW, other] });
      return undefined;
    });
    const fn = vi.mocked(fetch);
    const base = fn.getMockImplementation()!;
    fn.mockImplementation(async (url, init) =>
      String(url) === "/v1/workspaces/ws-1/views/other"
        ? new Promise<Response>((r) => (release = () => r(Response.json(other))))
        : base(url as string, init),
    );
    history.replaceState(null, "", "/console/v/project/p%201");
    render(<App />);
    expect(await screen.findByText("answer 1")).toBeTruthy();
    const before = itemReads(fn);
    await act(async () => {
      history.pushState(null, "", "/console/v/other/p%202");
      window.dispatchEvent(new PopStateEvent("popstate"));
    });
    expect(screen.queryByText("answer 1")).toBeNull();
    expect(await screen.findByText("Loading view…")).toBeTruthy();
    expect(urls(fn).some((u) => u.includes("p%202"))).toBe(false);
    expect(itemReads(fn)).toBe(before);
    await act(async () => release?.());
  });
});

describe("binding answers", () => {
  test("a failed refresh removes the stale value and shows its error inside the surface", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    let fail = false;
    mockApi(VIEW, (u) => (fail && u.includes("/items?") ? Response.json({ detail: "gone" }, { status: 500 }) : undefined));
    const { container } = render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    expect(await screen.findByText("answer 1")).toBeTruthy();
    fail = true;
    await act(async () => void vi.advanceTimersByTime(5000));
    const alert = await screen.findByRole("alert");
    expect(alert.getAttribute("data-binding")).toBe("/items");
    expect(alert.closest("[data-surface]")?.getAttribute("data-surface")).toBe("project");
    await waitFor(() => expect(screen.queryByText("answer 1")).toBeNull());
    expect(container.textContent).toContain("Items");
    // The error stands where the table's rows would be: no empty table beside it.
    expect(container.textContent).not.toContain("No items yet");
    expect(screen.getByText("Projects")).toBeTruthy();
  });

  test("reads slower than the refresh period still land, in the order they settle", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const pending: ((r: Response) => void)[] = [];
    mockApi(VIEW);
    const fn = vi.mocked(fetch);
    const base = fn.getMockImplementation()!;
    fn.mockImplementation(async (url, init) =>
      String(url).includes("/items?") ? new Promise<Response>((r) => pending.push(r)) : base(url as string, init),
    );
    render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    await waitFor(() => expect(pending).toHaveLength(1));
    await act(async () => void vi.advanceTimersByTime(5000));
    await waitFor(() => expect(pending).toHaveLength(2));
    await act(async () => pending[0](Response.json({ items: [{ title: "first" }] })));
    expect(await screen.findByText("first")).toBeTruthy();
    await act(async () => void vi.advanceTimersByTime(5000));
    await waitFor(() => expect(pending).toHaveLength(3));
    await act(async () => pending[1](Response.json({ detail: "slow" }, { status: 504 })));
    expect((await screen.findByRole("alert")).textContent).toContain("HTTP 504: slow");
  });

  test("new route parameters start a new surface; nothing from the old ones stays", async () => {
    mockApi(VIEW, (u) => (u.includes("/projects/p%202/") ? Response.json({ detail: "nope" }, { status: 404 }) : undefined));
    const { rerender } = render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    expect(await screen.findByText("answer 1")).toBeTruthy();
    rerender(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 2" } }} />);
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.queryByText("answer 1")).toBeNull();
  });

  test("only the newest read of a binding is applied, however the answers arrive", async () => {
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const pending: ((r: Response) => void)[] = [];
    mockApi(VIEW);
    const fn = vi.mocked(fetch);
    const base = fn.getMockImplementation()!;
    fn.mockImplementation(async (url, init) =>
      String(url).includes("/items?") ? new Promise<Response>((r) => pending.push(r)) : base(url as string, init),
    );
    render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    await waitFor(() => expect(pending).toHaveLength(1));
    await act(async () => void vi.advanceTimersByTime(5000));
    await waitFor(() => expect(pending).toHaveLength(2));
    await act(async () => pending[1](Response.json({ items: [{ title: "newer" }] })));
    expect(await screen.findByText("newer")).toBeTruthy();
    await act(async () => pending[0](Response.json({ detail: "late" }, { status: 504 })));
    expect(screen.getByText("newer")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("a component keeps the data that was answered when another of its bindings fails", async () => {
    const stat = { id: "both", component: "Stat", label: { "@path": "/label/text" }, value: { "@path": "/projects/total" } };
    const view = {
      ...VIEW,
      spec: { ...VIEW.spec, a2ui: [create, components([stat])], bindings: [...VIEW.spec.bindings, { path: "/label", operation: "listLanes" }] },
    };
    mockApi(view, (u) => {
      if (u.endsWith("/item-projects")) return Response.json({ detail: "down" }, { status: 503 });
      if (u.endsWith("/lanes")) return Response.json({ text: "Open projects" });
      return undefined;
    });
    const { container } = render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    expect(await screen.findByText("Open projects")).toBeTruthy();
    expect((await screen.findAllByRole("alert")).some((a) => a.getAttribute("data-binding") === "/projects")).toBe(true);
    expect(container.textContent).toContain("answer 1");
  });

  test("a deeper binding that was answered still shows when a binding above it fails", async () => {
    const base = components();
    const table = { id: "open", component: "Table", rows: { "@path": "/project/items/items" }, columns: [{ key: "title", header: "Title", kind: "text" }] };
    const view = {
      ...VIEW,
      spec: {
        ...VIEW.spec,
        a2ui: [create, { ...base, updateComponents: { ...base.updateComponents, components: [
          { id: "root", component: "Column", children: ["open", "whole"] },
          table,
          { id: "whole", component: "Stat", label: "Whole", value: { "@path": "/project/total" } },
        ] } }],
        bindings: [
          { path: "/project", operation: "listItemProjects" },
          { path: "/project/items", operation: "listItems", params: { project_id: "{project_id}" } },
        ],
      },
    };
    mockApi(view, (u) => (u.endsWith("/item-projects") ? Response.json({ detail: "down" }, { status: 503 }) : undefined));
    const { container } = render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    expect(await screen.findByText("answer 1")).toBeTruthy();
    // The outer failure still stands where its own data would be.
    const alerts = await screen.findAllByRole("alert");
    expect(alerts.map((a) => a.getAttribute("data-binding"))).toEqual(["/project"]);
    expect(container.textContent).not.toContain("Whole");
  });

  test("a surface named __proto__ renders, with no notice of its own", async () => {
    const proto = { version: "1.0", createSurface: { surfaceId: "__proto__", catalogId: CATALOG_ID } };
    const protoComponents = {
      version: "1.0",
      updateComponents: { surfaceId: "__proto__", components: [{ id: "root", component: "Stat", label: "Proto", value: { "@path": "/projects/total" } }] },
    };
    const view = { ...VIEW, spec: { ...VIEW.spec, a2ui: [proto, protoComponents] } };
    mockApi(view);
    const { container } = render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    await waitFor(() => expect(container.querySelector('[data-surface="__proto__"]')?.textContent).toContain("3"));
  });

  test("a failed binding only an unreachable component names still shows its error", async () => {
    const orphan = { id: "orphan", component: "Stat", label: "Hidden", value: { "@path": "/projects/total" } };
    const base = components();
    const view = {
      ...VIEW,
      spec: { ...VIEW.spec, a2ui: [create, { ...base, updateComponents: { ...base.updateComponents, components: [
        { id: "root", component: "Column", children: ["title", "open"] },
        ...base.updateComponents.components.slice(1),
        orphan,
      ] } }] },
    };
    mockApi(view, (u) => (u.endsWith("/item-projects") ? Response.json({ detail: "down" }, { status: 503 }) : undefined));
    render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    const alert = await screen.findByRole("alert");
    expect(alert.getAttribute("data-binding")).toBe("/projects");
    expect(alert.textContent).toContain("HTTP 503: down");
  });

  test("every surface gets the bindings' answers", async () => {
    const second = { version: "1.0", createSurface: { surfaceId: "side", catalogId: CATALOG_ID } };
    const sideComponents = {
      version: "1.0",
      updateComponents: { surfaceId: "side", components: [{ id: "root", component: "Stat", label: "Total", value: { "@path": "/projects/total" } }] },
    };
    const view = { ...VIEW, spec: { ...VIEW.spec, a2ui: [create, components(), second, sideComponents] } };
    mockApi(view);
    const { container } = render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    await waitFor(() => expect(container.querySelector('[data-surface="side"]')?.textContent).toContain("3"));
  });
});

describe("a view outside the catalog", () => {
  test("is refused before rendering, and none of its bindings is read", async () => {
    const view = { ...VIEW, spec: { ...VIEW.spec, a2ui: [create, components([{ id: "m", component: "Marquee", text: "hi" }])] } };
    const fn = mockApi(view);
    render(<ViewPage workspaceId="ws-1" target={{ viewId: "project", params: { project_id: "p 1" } }} />);
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain('component "Marquee" (m) is outside the catalog');
    expect(screen.queryByText("Items")).toBeNull();
    expect(urls(fn)).toEqual(["/v1/workspaces/ws-1/views/project"]);
  });

  test("viewErrors refuses unknown components, invalid props, other catalogs and other message kinds", () => {
    expect(viewErrors(VIEW.spec)).toEqual([]);
    expect(viewErrors({ ...VIEW.spec, a2ui: [create, components([{ id: "b", component: "Button" }])] })[0]).toMatch(/outside the catalog/);
    expect(viewErrors({ ...VIEW.spec, a2ui: [create, components([{ id: "h", component: "Heading" }])] })[0]).toMatch(/does not match the catalog/);
    expect(viewErrors({ ...VIEW.spec, a2ui: [{ version: "1.0", createSurface: { surfaceId: "project", catalogId: "basic" } }] })[0]).toMatch(/catalogId/);
    expect(viewErrors({ ...VIEW.spec, a2ui: [create, { version: "1.0", updateDataModel: { surfaceId: "project", path: "/", value: 1 } }] })[0]).toMatch(/only createSurface/);
    expect(viewErrors({ ...VIEW.spec, a2ui: [components()] })[0]).toMatch(/not created first/);
    // Components carried inline by createSurface are held to the catalog too.
    const inline = { version: "1.0", createSurface: { ...create.createSurface, components: [{ id: "root", component: "Marquee" }] } };
    expect(viewErrors({ ...VIEW.spec, a2ui: [inline] })[0]).toMatch(/"Marquee" \(root\) is outside the catalog/);
  });
});

describe("the runtime's rules", () => {
  test("a console path names a view by id or by its own route", () => {
    const views = [VIEW, { id: "board", spec: { route: "/board", a2ui: [] } }];
    expect(consoleSegments({ pathname: "/console/v/project/a%2Fb", hash: "" })).toEqual(["v", "project", "a/b"]);
    expect(consoleSegments({ pathname: "/console/x", hash: "#/board" })).toEqual(["board"]);
    expect(viewTarget(["v", "project", "p1"], views)).toEqual({ viewId: "project", positional: ["p1"] });
    expect(viewTarget(["board"], views)).toEqual({ viewId: "board", params: {} });
    expect(viewTarget(["projects", "p1"], views)).toEqual({ viewId: "project", params: { project_id: "p1" } });
    expect(viewTarget(["projects", ""], views)).toBeNull();
    expect(viewTarget(["nothing"], views)).toBeNull();
    // A literal route beats a parameter in the same place, whichever is listed first.
    const summary = { id: "summary", spec: { route: "/projects/summary", a2ui: [] } };
    expect(viewTarget(["projects", "summary"], [...views, summary])).toEqual({ viewId: "summary", params: {} });
    expect(viewTarget(["projects", "summary"], [summary, ...views])).toEqual({ viewId: "summary", params: {} });
    expect(viewTarget(["projects", "p1"], [...views, summary])).toEqual({ viewId: "project", params: { project_id: "p1" } });
  });

  test("binding URLs, the workspace never a parameter, and the refresh minimum", () => {
    expect(bindingUrl({ path: "/v", operation: "getView", params: { view_id: "a/b" } }, "w s", {})).toBe("/v1/workspaces/w%20s/views/a%2Fb");
    expect(() => bindingUrl({ path: "/v", operation: "listViews", params: { workspace_id: "x" } }, "w", {})).toThrow(/workspace/);
    expect(() => bindingUrl({ path: "/v", operation: "toString" }, "w", {})).toThrow(/not an operation/);
    // A dot segment from the route would resolve to another API path: it is never sent.
    for (const dots of ["..", ".", "%2e%2E", ""])
      expect(() => bindingUrl({ path: "/v", operation: "getView", params: { view_id: "{id}" } }, "w", { id: dots })).toThrow(BindingError);
    // GETs a viewer may not call (the sign-in polls write sign-in state) are not readable.
    expect(() => bindingUrl({ path: "/v", operation: "pollCodexSignIn", params: { flow_id: "f" } }, "w", {})).toThrow(/not an operation/);
    expect(() => bindingUrl({ path: "/v", operation: "pollClaudeSignIn", params: { flow_id: "f" } }, "w", {})).toThrow(/not an operation/);
    expect(refreshMs({ path: "/", operation: "x", refresh_seconds: 0 })).toBe(5000);
    expect(refreshMs({ path: "/", operation: "x", refresh_seconds: 60 })).toBe(60000);
    expect(refreshMs({ path: "/", operation: "x" })).toBeNull();
  });

  // get-operations.json is the server's viewer GETs (python console/scripts/operations.py; pytest
  // tests/test_console_view_operations.py holds it to permissions.OPERATIONS and the view validator).
  test("get-operations.json names only viewer GETs of spec/openapi.json, and none the server does not route", () => {
    const paths = openapi.paths as Record<string, { get?: { operationId?: string; "x-sortyard-roles"?: string[] } }>;
    for (const [name, path] of Object.entries(operations)) {
      expect(paths[path]?.get?.operationId).toBe(name);
      expect(paths[path]?.get?.["x-sortyard-roles"]).toContain("viewer");
    }
    expect(() => bindingUrl({ path: "/p", operation: "getProject", params: { project_id: "p" } }, "w", {})).toThrow(/not an operation/);
  });
});

// The built-in Pickup Preview view (src/sortyard/console/views/pickup.json, beside board.json):
// opened at its own route, it reads getPickupPreview for the route's project and fills its tables
// (the lanes table with each lane's slots, free slots and the slots this project holds); a project
// with nothing queued shows each table's empty state, never an error nor a stray caption.
describe("the built-in Pickup Preview view", () => {
  const PREVIEW = {
    project_id: "proj-a",
    lane_id: null,
    computed_at: "2026-12-09T00:00:00+00:00",
    lanes: [
      { lane: "walwarden", slots: 3, free: 0, held: 2 },
      { lane: "gatekeep", slots: 5, free: 4, held: 1 },
      { lane: "quarry", slots: 7, free: 6, held: 0 },
    ],
    queue: [
      { item_id: "item-d", title: "Waits on a withdrawn item", lane: "walwarden", state: "admitted", position: 0, reason: "held-ended-blocker", blockers: ["item-w"] },
      { item_id: "item-a", title: "Ready to go", lane: "walwarden", state: "admitted", position: 1, reason: "eligible", blockers: [] },
    ],
    slots: [
      { item_id: "item-s", title: "In its build", lane: "walwarden", state: "building", state_kind: "work", granted_at: "2026-12-08T23:00:00+00:00" },
      { item_id: "item-t", title: "In its review", lane: "walwarden", state: "reviewing", state_kind: "work", granted_at: "2026-12-08T23:10:00+00:00" },
      { item_id: "item-g", title: "Gatekept", lane: "gatekeep", state: "building", state_kind: "work", granted_at: "2026-12-08T23:20:00+00:00" },
    ],
    next_claims: [{ item_id: "item-a", lane: "walwarden" }],
  };
  const EMPTY = { ...PREVIEW, lanes: [], queue: [], slots: [], next_claims: [] };
  const open = (preview: unknown) => {
    const fn = mockApi(VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views") return Response.json({ items: [PICKUP] });
      if (u === "/v1/workspaces/ws-1/views/pickup") return Response.json(PICKUP);
      if (u === "/v1/workspaces/ws-1/pickup-preview?project_id=proj-a") return Response.json(preview);
      return undefined;
    });
    history.replaceState(null, "", "/console/pickup/proj-a");
    render(<App />);
    return fn;
  };

  test("the view keeps the console's rules", () => {
    expect(PICKUP.spec.route).toBe("/pickup/{project_id}");
    expect(viewErrors(PICKUP.spec)).toEqual([]);
    expect(PICKUP.spec.bindings.map((b) => b.operation)).toEqual(["getPickupPreview"]);
  });

  test("with seeded data: the queue with reasons, the next claims, and each lane's slots, free and held", async () => {
    const fn = open(PREVIEW);
    expect(await screen.findByText("held-ended-blocker")).toBeTruthy();
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/pickup-preview?project_id=proj-a");
    expect(screen.getByText("Pickup Preview", { selector: "h2" })).toBeTruthy();
    // The view's tables, in its order: lanes, queue, next claims, slot holders.
    const tables = [...document.querySelectorAll("sortyard-console-table")] as HTMLElement[];
    expect(tables).toHaveLength(4);
    const table = (heading: string) => tables[["Lanes", "Queue", "Next claims", "Holding a slot"].indexOf(heading)];
    for (const h of ["Lanes", "Queue", "Next claims", "Holding a slot"]) expect(screen.getByText(h, { selector: "h3" })).toBeTruthy();
    const queue = within(table("Queue"));
    expect(queue.getByText("item-d")).toBeTruthy();
    expect(queue.getByText("Waits on a withdrawn item")).toBeTruthy();
    expect(queue.getByText("item-w")).toBeTruthy();
    expect(queue.getByText("eligible")).toBeTruthy();
    const claims = within(table("Next claims"));
    expect(claims.getByText("item-a")).toBeTruthy();
    expect(claims.queryByText("item-d")).toBeNull();
    expect(within(table("Holding a slot")).getByText("item-s")).toBeTruthy();
    // The lanes table: one row per lane returned, each with its slots, free slots and held slots.
    const lanes = table("Lanes");
    expect(within(lanes).getByText("Held here")).toBeTruthy();
    const rows = [...lanes.querySelectorAll("tbody tr")].map((tr) =>
      [...tr.querySelectorAll("td")].map((td) => td.textContent?.trim()),
    );
    expect(rows).toEqual([
      ["walwarden", "3", "0", "2"],
      ["gatekeep", "5", "4", "1"],
      ["quarry", "7", "6", "0"],
    ]);
    // No per-lane tiles with captions the read cannot fill.
    expect(document.querySelector("sortyard-console-stat")).toBeNull();
    expect(screen.queryByText("slots free")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("with no data: each table's empty state, not an error", async () => {
    open(EMPTY);
    expect(await screen.findByText("Nothing is queued in this project")).toBeTruthy();
    expect(screen.getByText("No item will be claimed next")).toBeTruthy();
    expect(screen.getByText("No item of this project holds a slot")).toBeTruthy();
    expect(screen.getByText("No lane holds or waits on this project's items")).toBeTruthy();
    expect(document.querySelector("sortyard-console-stat")).toBeNull();
    expect(screen.queryByText("slots free")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

// The built-in throughput view (sy-console-view-throughput, owner intent I96), as shipped in
// src/sortyard/console/views/throughput.json beside board.json, opened at its own route.
describe("the throughput view", () => {
  const THROUGHPUT = served({ ...throughputView, builtin: true });
  const days = (n: number, fill: (i: number) => Record<string, unknown>) =>
    Array.from({ length: n }, (_, i) => ({
      date: `2026-12-${String(i + 1).padStart(2, "0")}`,
      merged: 0,
      withdrawn: 0,
      escalations: 0,
      merge_hours_median: null,
      merge_hours_p90: null,
      ...fill(i),
    }));
  const answer = (
    n: number,
    fill: (i: number) => Record<string, unknown>,
    oldest: Record<string, unknown>,
    window: Record<string, unknown> = { merged: 0, merge_hours_median: null, merge_hours_p90: null },
  ) => ({
    project_id: "proj-tp",
    days: n,
    window_start: "2026-12-01T00:00:00+00:00",
    computed_at: "2026-12-14T12:00:00+00:00",
    window,
    daily: days(n, fill),
    hours_by_state: {},
    oldest_open: oldest,
  });
  // The seeded window's merges, by day index (see open): 12-01: 1 at 4 h; 12-02: 2 at a median of
  // 9 h; 12-14 (today): 3 at 2.5 h.
  const seed: Record<number, Record<string, unknown>> = { 0: { merged: 1, merge_hours_median: 4 }, 1: { merged: 2, merge_hours_median: 9 }, 13: { merged: 3, merge_hours_median: 2.5 } };
  // getItemThroughput's seeded daily[], as the 14-day read answers it.
  const seededDaily = days(14, (i) => seed[i] ?? {}) as { date: string; merged: number }[];
  function open(seeded: boolean) {
    const fn = mockApi(THROUGHPUT, (u) => {
      if (u === "/v1/workspaces/ws-1/views") return Response.json({ items: [THROUGHPUT] });
      if (u === "/v1/workspaces/ws-1/views/throughput") return Response.json(THROUGHPUT);
      const m = /^\/v1\/workspaces\/ws-1\/item-throughput\?(.*)$/.exec(u);
      if (!m) return undefined;
      const q = new URLSearchParams(m[1]);
      if (q.get("project_id") !== "proj-tp") return Response.json({ detail: "wrong project" }, { status: 403 });
      const n = Number(q.get("days"));
      if (!seeded) return Response.json(answer(n, () => ({}), {}));
      const oldest = {
        work: { item_id: "tp-open", state: "building", entered_at: "2026-12-10T00:00:00+00:00", age_seconds: 388800 },
        need: { item_id: "tp-need", state: "escalated", entered_at: "2026-12-09T00:00:00+00:00", age_seconds: 475200 },
        decision: { item_id: "tp-decide", state: "decision", entered_at: "2026-12-11T00:00:00+00:00", age_seconds: 302400 },
      };
      // Only the 14-day read is answered: a read of any other window is not the view's.
      if (n !== 14) return Response.json({ detail: "not the view's window" }, { status: 400 });
      // The window's merges: 12-01: 1 at 4 h; 12-02: 2 at a median of 9 h; 12-14 (today): 3 at
      // 2.5 h. The window's own figures (6 merges, 5.5 h) are over all six, not today's.
      return Response.json(answer(n, (i) => seed[i] ?? {}, oldest, { merged: 6, merge_hours_median: 5.5, merge_hours_p90: 11 }));
    });
    history.replaceState(null, "", "/console/throughput/proj-tp");
    const { container } = render(<App />);
    return { fn, container };
  }
  const stat = (label: string) => screen.getByText(label).parentElement as HTMLElement;
  // What a chart drew, read back from its SVG: each plotted point as [x-axis label, value]. The
  // value is the point's height read on the chart's own y axis (its tick labels and their
  // positions); the label is the x tick at the point's x. A bar chart's ticks are drawn for every
  // other day only, so a bar's day is read by `bars` from the bar itself (its tooltip), not here.
  const figure = (caption: string) => screen.getByText(caption, { selector: "figcaption" }).parentElement as HTMLElement;
  const num = (el: Element, a: string) => Number(el.getAttribute(a));
  // A value on the chart's own y axis, from the drawn y position (its tick labels and their positions).
  function yScale(fig: HTMLElement) {
    const ys = [...fig.querySelectorAll(".recharts-yAxis-tick-labels text")].map((t) => [num(t, "y"), Number(t.textContent)] as const);
    const [[y0, v0], [y1, v1]] = [ys[0], ys[ys.length - 1]];
    return (y: number) => Math.round((v0 + ((y - y0) * (v1 - v0)) / (y1 - y0)) * 100) / 100;
  }
  function plotted(fig: HTMLElement): [string, number][] {
    const value = yScale(fig);
    const xs = [...fig.querySelectorAll(".recharts-xAxis-tick-labels text")].map((t) => [num(t, "x"), t.textContent ?? ""] as const);
    const at = (x: number) => xs.find(([tx]) => Math.abs(tx - x) < 1)?.[1] ?? `x=${x}`;
    const d = fig.querySelector("path.recharts-line-curve")?.getAttribute("d") ?? "";
    // The curve's points: the M point, then the end point of each C (cubic) segment.
    const points = [...d.matchAll(/([MLC])([^MLC]*)/g)].map(([, , args]) => args.split(",").map(Number).slice(-2));
    return points.map(([x, y]) => [at(x), value(y)]);
  }
  // Each bar a bar chart drew, as [its day, its value], both read from the chart: the pointer is put
  // over the bar's middle and the day is the label of the tooltip the chart shows there; the value
  // is the bar's drawn height on the chart's y axis, and the tooltip's value must agree with it.
  // Nothing here assigns a day by the bar's position.
  async function bars(fig: HTMLElement): Promise<[string, number][]> {
    const value = yScale(fig);
    const surface = fig.querySelector(".recharts-surface") as Element;
    const drawn: [string, number][] = [];
    for (const r of fig.querySelectorAll("path.recharts-rectangle")) {
      const x = num(r, "x") + num(r, "width") / 2;
      const y = num(r, "y") + num(r, "height") / 2;
      fireEvent.mouseMove(surface, { clientX: x, clientY: y });
      const tip = await waitFor(() => {
        const t = fig.querySelector(".recharts-tooltip-wrapper .grid") as HTMLElement | null;
        expect(t?.textContent ?? "").not.toBe("");
        return t as HTMLElement;
      });
      const day = (tip.firstElementChild as HTMLElement).textContent ?? "";
      const height = value(num(r, "y"));
      expect([day, Number(tip.querySelector(".font-mono")?.textContent)]).toEqual([day, height]);
      drawn.push([day, height]);
      fireEvent.mouseLeave(surface);
    }
    return drawn;
  }

  test("opening /throughput/{project_id} renders the tiles and both charts from the seeded reads", async () => {
    const { fn, container } = open(true);
    expect(await screen.findByText("Throughput", { selector: "h1, h2, h3, h4" })).toBeTruthy();
    // The tiles are the whole window's figures, from the same read both charts plot.
    await waitFor(() => expect(stat("Merged, last 14 UTC days").textContent).toBe("Merged, last 14 UTC days6"));
    expect(stat("Median hours from admission to merge, last 14 UTC days").textContent).toBe("Median hours from admission to merge, last 14 UTC days5.5");
    expect(stat("Oldest open item in work").textContent).toContain("tp-open");
    expect(stat("Oldest open item in work").textContent).toContain("2026-12-10T00:00:00+00:00");
    expect(new Set(urls(fn).filter((u) => u.includes("/item-throughput")))).toEqual(
      new Set(["/v1/workspaces/ws-1/item-throughput?project_id=proj-tp&days=14"]),
    );
    await waitFor(() => expect(container.querySelector(".recharts-bar")).not.toBeNull());
    await waitFor(() => expect(container.querySelector(".recharts-line")).not.toBeNull());
    expect(screen.getByText("Merged")).toBeTruthy();
    expect(screen.getByText("Median hours from admission to merge")).toBeTruthy();
    // Both charts plot the 14-day window's seeded days and values, the earlier days' merges
    // included.
    const merges = figure("Merged");
    // Every seeded day with merges is a bar at that day with that height: (day, value) pairs read
    // from the drawn chart, against the seeded daily[].date and daily[].merged.
    const merging = seededDaily.filter((d) => d.merged > 0).map((d) => [d.date, d.merged]);
    expect(merging).toEqual([["2026-12-01", 1], ["2026-12-02", 2], ["2026-12-14", 3]]);
    expect(await bars(merges)).toEqual(merging);
    const mergeTime = figure("Median hours from admission to merge");
    expect(plotted(mergeTime)).toEqual([["2026-12-01", 4], ["2026-12-02", 9], ["2026-12-14", 2.5]]);
    // Each open state kind's oldest item has its tile.
    for (const [label, item, at] of [
      ["Oldest open item waiting on a person", "tp-need", "2026-12-09T00:00:00+00:00"],
      ["Oldest open item awaiting a decision", "tp-decide", "2026-12-11T00:00:00+00:00"],
    ]) {
      expect(stat(label).textContent).toContain(item);
      expect(stat(label).textContent).toContain(at);
    }
    expect(stat("Oldest open item in the queue").textContent).toBe("Oldest open item in the queue");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.textContent).not.toContain("No data");
  });

  test("with no data it renders the empty state, not an error", async () => {
    const { container } = open(false);
    await waitFor(() => expect(stat("Merged, last 14 UTC days").textContent).toBe("Merged, last 14 UTC days0"));
    expect(stat("Median hours from admission to merge, last 14 UTC days").textContent).toBe("Median hours from admission to merge, last 14 UTC days");
    // No merge in the window: the median line has nothing to plot and says so.
    await waitFor(() => expect(container.textContent).toContain("No data"));
    expect(stat("Oldest open item in work").textContent).toBe("Oldest open item in work");
    expect(stat("Oldest open item waiting on a person").textContent).toBe("Oldest open item waiting on a person");
    expect(stat("Oldest open item awaiting a decision").textContent).toBe("Oldest open item awaiting a decision");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.querySelector(".recharts-line")).toBeNull();
  });
});


// The built-in runs view (src/sortyard/console/views/runs.json, sy-console-view-runs), as the API
// serves it: opened at its own route, its two listRuns bindings fill its tables.
describe("the built-in runs view", () => {
  const RUNS_VIEW = served({ ...RUNS, builtin: true });
  const STAYS = [
    { item_id: "BUILD-7", title: "Being built", sequence: 2, state: "building", state_kind: "work", owner: "worker", dispatch: 4, attempt: 2, entered_at: "2026-12-09T01:00:00Z", left_at: null, deadline: "2026-12-09T01:30:00Z" },
  ];
  const DAY = [...STAYS, { ...STAYS[0], sequence: 1, state: "admitted", owner: "kernel", dispatch: null, attempt: null, left_at: "2026-12-09T01:00:00Z", deadline: null }];
  function mockRuns(open: unknown[], day: unknown[]) {
    return mockApi(RUNS_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/runs") return Response.json(RUNS_VIEW);
      if (!u.startsWith("/v1/workspaces/ws-1/runs?")) return undefined;
      const q = new URL(u, "http://x").searchParams;
      if (q.get("project_id") !== "p1") return Response.json({ detail: "wrong project" }, { status: 403 });
      if (q.get("open") === "true") return Response.json({ items: open, next_cursor: null });
      if (q.get("since")) return Response.json({ items: day, next_cursor: null });
      return undefined;
    });
  }

  test("/runs/{project_id} renders the open stays and the last day's, each row linking to its item", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-09T02:00:00Z"));
    const fn = mockRuns(STAYS, DAY);
    history.replaceState(null, "", "/console/runs/p1");
    render(<App />);
    expect(await screen.findByText("Open stays")).toBeTruthy();
    const tables = await waitFor(() => {
      const t = screen.getAllByRole("table");
      expect(t).toHaveLength(2);
      expect(within(t[1]).getByText("admitted")).toBeTruthy();
      return t;
    });
    const open = within(tables[0]);
    for (const text of ["building", "worker", "4", "2", "2026-12-09T01:30:00Z"]) expect(open.getByText(text)).toBeTruthy();
    expect(open.getByText("BUILD-7").closest("a")?.getAttribute("href")).toBe("#/items/BUILD-7");
    expect(within(tables[1]).getAllByText("BUILD-7").map((a) => a.closest("a")?.getAttribute("href"))).toEqual(["#/items/BUILD-7", "#/items/BUILD-7"]);
    expect(screen.queryByRole("alert")).toBeNull();
    // The last day is the day before the read, in the URL the console sends.
    const reads = urls(fn).filter((u) => u.includes("/runs?"));
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&open=true");
    expect(reads).toContain(`/v1/workspaces/ws-1/runs?project_id=p1&since=${encodeURIComponent("2026-12-08T02:00:00.000Z")}`);
  });

  // listRuns answers a page at a time (limit 50): the console reads every page through next_cursor,
  // so stays past the first page are on screen, and a list longer than it reads says so.
  test("stays past the first page are read through next_cursor and shown", async () => {
    const many = (n: number, from = 0) => Array.from({ length: n }, (_, i) => ({ ...STAYS[0], item_id: `OPEN-${from + i}` }));
    const fn = mockApi(RUNS_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/runs") return Response.json(RUNS_VIEW);
      if (!u.startsWith("/v1/workspaces/ws-1/runs?")) return undefined;
      const q = new URL(u, "http://x").searchParams;
      if (q.get("project_id") !== "p1") return Response.json({ detail: "wrong project" }, { status: 403 });
      // Open stays: two pages. The last day: a page after every page, more than the console reads.
      if (q.get("open") === "true")
        return q.get("cursor") === "o:50" ? Response.json({ items: many(3, 50), next_cursor: null }) : Response.json({ items: many(50), next_cursor: "o:50" });
      if (q.get("since")) {
        const at = Number((q.get("cursor") ?? "o:0").slice(2));
        return Response.json({ items: many(1, 1000 + at), next_cursor: `o:${at + 1}` });
      }
      return undefined;
    });
    history.replaceState(null, "", "/console/runs/p1");
    render(<App />);
    const open = await waitFor(() => {
      const t = screen.getAllByRole("table")[0];
      expect(within(t).getByText("OPEN-52")).toBeTruthy();
      return within(t);
    });
    expect(open.getByText("OPEN-0")).toBeTruthy();
    expect(open.getAllByRole("link")).toHaveLength(53);
    const reads = urls(fn).filter((u) => u.includes("open=true"));
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&open=true&cursor=o%3A50");
    // The last day's list never ends: the console stops at its page limit and says rows are missing.
    const notice = await screen.findByText(/more rows than the first 20 pages/);
    expect(notice.getAttribute("data-binding")).toBe("/day");
    expect(within(screen.getAllByRole("table")[1]).getAllByRole("link")).toHaveLength(20);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // sy-console-view-runs-finding-4217978162f26432: a listRuns answer longer than the console's
  // page limit (MAX_PAGES, 20) is read on by the viewer from its kept next_cursor, and a refresh
  // reads again from the start as many pages as the viewer reached; a list read whole is as before.
  describe("load more and refresh", () => {
    // The last day: 25 pages of 2 stays (cursor "d:<page>"); the open stays: one page.
    // `hold` may keep a page's answer back (a slow request): what it returns is answered instead.
    function mockDay(total: { pages: number }, hold: (page: number) => Promise<Response> | undefined = () => undefined) {
      return mockApi(RUNS_VIEW, (u) => {
        if (u === "/v1/workspaces/ws-1/views/runs") return Response.json(RUNS_VIEW);
        if (!u.startsWith("/v1/workspaces/ws-1/runs?")) return undefined;
        const q = new URL(u, "http://x").searchParams;
        if (q.get("open") === "true") return Response.json({ items: [], next_cursor: null });
        const p = Number((q.get("cursor") ?? "d:0").slice(2));
        const held = hold(p);
        if (held) return held;
        const rows = [0, 1].map((k) => ({ ...DAY[1], item_id: `DAY-${p * 2 + k}` }));
        return Response.json({ items: rows, next_cursor: p + 1 < total.pages ? `d:${p + 1}` : null });
      });
    }
    const dayIds = () => within(screen.getAllByRole("table")[1]).getAllByRole("link").map((a) => a.textContent);
    const ids = (n: number) => Array.from({ length: n }, (_, i) => `DAY-${i}`);
    const notice = () => screen.queryAllByRole("status").find((n) => n.getAttribute("data-binding") === "/day");
    const loadMore = () => screen.queryByRole("button", { name: /load more/i });
    const dayReads = (fn: ReturnType<typeof mockApi>) => urls(fn).filter((u) => u.includes("since="));

    test("CASE 1-2: 'load more' reads pages 21-25 in order, and a refresh reads all 25 again from the start", async () => {
      vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
      const total = { pages: 25 };
      const fn = mockDay(total);
      history.replaceState(null, "", "/console/runs/p1");
      render(<App />);
      await waitFor(() => expect(dayIds()).toEqual(ids(40)));
      expect(notice()?.textContent).toMatch(/more rows/);
      expect(loadMore()).toBeTruthy();
      expect(dayReads(fn)).toHaveLength(20);
      // CASE 1: the next pages, from the kept cursor, appended in order.
      fireEvent.click(loadMore()!);
      await waitFor(() => expect(dayIds()).toEqual(ids(50)));
      expect(dayReads(fn).slice(20, 21)[0]).toContain("cursor=d%3A20");
      expect(dayReads(fn)).toHaveLength(25);
      expect(notice()).toBeUndefined();
      expect(loadMore()).toBeNull();
      // CASE 2: the day's refresh (60 s) reads from page one the 25 pages loaded, not 20 (and,
      // when the list has grown meanwhile, not past them either: what was loaded is what is kept).
      total.pages = 27;
      const before = dayReads(fn).length;
      await act(async () => void vi.advanceTimersByTime(60_000));
      await waitFor(() => expect(dayReads(fn).length).toBe(before + 25));
      const again = dayReads(fn).slice(before);
      expect(again[0]).not.toContain("cursor=");
      expect(again[24]).toContain("cursor=d%3A24");
      await waitFor(() => expect(notice()?.textContent).toMatch(/more rows than the first 25 pages/));
      expect(dayIds()).toEqual(ids(50));
      expect(dayReads(fn)).toHaveLength(before + 25);
      // And the grown list reads on from there.
      fireEvent.click(loadMore()!);
      await waitFor(() => expect(dayIds()).toEqual(ids(54)));
      expect(notice()).toBeUndefined();
      expect(loadMore()).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
    });

    // stale-load-resets-refresh-limit: a 'load more' whose answer lands after a refresh already
    // showed more pages (it failed, or it reached fewer pages) is discarded whole: the refreshes
    // after it still read every page on screen, not the stale read's count.
    test.each([
      ["fails", () => new Response("{}", { status: 500 })],
      ["reaches fewer pages", () => Response.json({ items: [{ ...DAY[1], item_id: "DAY-40" }], next_cursor: null })],
    ])("CASE 2: a 'load more' that %s after a refresh showed more pages leaves the refresh reading them all", async (_, late) => {
      vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
      const total = { pages: 25 };
      let release: (r: Response) => void = () => {};
      let held = false;
      // The first read of page 21 (the 'load more') waits until released.
      const fn = mockDay(total, (p) => {
        if (p !== 20 || held) return undefined;
        held = true;
        return new Promise<Response>((r) => (release = r));
      });
      history.replaceState(null, "", "/console/runs/p1");
      render(<App />);
      await waitFor(() => expect(dayIds()).toEqual(ids(40)));
      fireEvent.click(loadMore()!);
      await waitFor(() => expect(held).toBe(true));
      // The refresh while it waits reads the pages the load may reach: the list has 27 by now.
      total.pages = 27;
      await act(async () => void vi.advanceTimersByTime(60_000));
      await waitFor(() => expect(dayIds()).toEqual(ids(54)));
      expect(notice()).toBeUndefined();
      // The held read lands late, and is discarded: nothing on screen changes.
      await act(async () => release(late()));
      await waitFor(() => expect(loadMore()).toBeNull());
      expect(dayIds()).toEqual(ids(54));
      expect(screen.queryByRole("alert")).toBeNull();
      // The next refresh reads the 27 pages shown, from the start, not 20 or the stale read's 21.
      const before = dayReads(fn).length;
      await act(async () => void vi.advanceTimersByTime(60_000));
      await waitFor(() => expect(dayReads(fn).length).toBe(before + 27));
      expect(dayReads(fn)[before]).not.toContain("cursor=");
      expect(dayIds()).toEqual(ids(54));
      expect(notice()).toBeUndefined();
      expect(screen.queryByRole("alert")).toBeNull();
    });

    test("CASE 3: a list read whole within 20 pages shows no notice and no control", async () => {
      const fn = mockDay({ pages: 20 });
      history.replaceState(null, "", "/console/runs/p1");
      render(<App />);
      await waitFor(() => expect(dayIds()).toEqual(ids(40)));
      expect(dayReads(fn)).toHaveLength(20);
      expect(notice()).toBeUndefined();
      expect(loadMore()).toBeNull();
      expect(screen.queryByRole("button", { name: /next 20 pages/i })).toBeNull();
    });
  });

  test("with no stays it shows the empty states, not an error", async () => {
    mockRuns([], []);
    history.replaceState(null, "", "/console/runs/p1");
    render(<App />);
    expect(await screen.findByText("No open stays in this project")).toBeTruthy();
    expect(await screen.findByText("No stays in the last day")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("its spec keeps the console's rules, and {now-<hours>h} is filled at each read", () => {
    expect(viewErrors(RUNS.spec)).toEqual([]);
    const day = { path: "/d", operation: "listRuns", params: { project_id: "p", since: "{now-24h}" } };
    expect(bindingUrl(day, "w", {}, () => Date.parse("2026-12-09T00:00:00Z"))).toBe("/v1/workspaces/w/runs?project_id=p&since=2026-12-08T00%3A00%3A00.000Z");
    expect(() => bindingUrl({ ...day, params: { since: "{now-9000h}" } }, "w", {})).toThrow(BindingError);
  });
});

// The built-in chains view (src/sortyard/console/views/chains.json, sy-console-view-chains), as the
// API serves it: opened at /chains/{project_id}, its listItems state_kind=work binding fills its table.
describe("the built-in chains view", () => {
  const CHAINS_VIEW = served({ ...CHAINS, builtin: true });
  const WORK = [
    { id: "BUILD-7", title: "Being built", milestone_id: null, lane: "python", repository: "o/r", state: "building", state_kind: "work", entered_at: "2026-12-09T01:00:00Z" },
    { id: "FIX-9", title: "Being fixed", milestone_id: null, lane: "web", repository: "o/r", state: "fixing", state_kind: "work", entered_at: "2026-12-08T02:00:00Z" },
  ];
  // Each listItems state_kind=work read of p1 answers the next of `answers` (the last one after).
  function mockChains(...answers: unknown[][]) {
    let reads = 0;
    return mockApi(CHAINS_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/chains") return Response.json(CHAINS_VIEW);
      if (!u.startsWith("/v1/workspaces/ws-1/projects/")) return undefined;
      if (!u.startsWith("/v1/workspaces/ws-1/projects/p1/items?")) return Response.json({ detail: "wrong project" }, { status: 403 });
      const q = new URL(u, "http://x").searchParams;
      if (q.get("state_kind") !== "work") return Response.json({ detail: "not the work read" }, { status: 400 });
      const items = answers[Math.min(reads++, answers.length - 1)];
      return Response.json({ items, next_cursor: null });
    });
  }
  // The table as a user reads it: each body row as {header: cell text}, by the header above it.
  function tableRows(): Record<string, string>[] {
    const [head, ...body] = within(screen.getByRole("table")).getAllByRole("row");
    const headers = within(head).getAllByRole("columnheader").map((h) => h.textContent ?? "");
    return body
      .map((r) => within(r).queryAllByRole("cell").map((c) => c.textContent ?? ""))
      .filter((cells) => cells.length === headers.length)
      .map((cells) => Object.fromEntries(headers.map((h, i) => [h, cells[i]])));
  }
  const SHOWN = [
    { Item: "BUILD-7", Title: "Being built", State: "building", Lane: "python", Entered: "2026-12-09T01:00:00Z" },
    { Item: "FIX-9", Title: "Being fixed", State: "fixing", Lane: "web", Entered: "2026-12-08T02:00:00Z" },
  ];

  test("/chains/{project_id} renders the project's items in work, each row linking to its item", async () => {
    const fn = mockChains(WORK);
    history.replaceState(null, "", "/console/chains/p1");
    render(<App />);
    expect(await screen.findByText("Items in work")).toBeTruthy();
    // Each item's values sit under their own headers, entered_at as the read gives it (not an age).
    await waitFor(() => expect(tableRows()).toEqual(SHOWN));
    const table = within(screen.getByRole("table"));
    expect(table.getByText("BUILD-7").closest("a")?.getAttribute("href")).toBe("#/items/BUILD-7");
    expect(table.getByText("FIX-9").closest("a")?.getAttribute("href")).toBe("#/items/FIX-9");
    expect(table.queryByText(/owner|age/i)).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/projects/p1/items?state_kind=work");
  });

  test("with no items in work it shows the empty state, not an error", async () => {
    // The first read answers the items; the refresh 30 s later answers none. The empty state is
    // what the empty answer, once applied, shows: the rows it replaced are gone.
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const fn = mockChains(WORK, []);
    history.replaceState(null, "", "/console/chains/p1");
    render(<App />);
    await waitFor(() => expect(tableRows()).toEqual(SHOWN));
    expect(screen.queryByText("No items in work in this project")).toBeNull();
    await act(async () => void vi.advanceTimersByTime(30000));
    await waitFor(() => expect(screen.getByText("No items in work in this project")).toBeTruthy());
    expect(urls(fn).filter((u) => u === "/v1/workspaces/ws-1/projects/p1/items?state_kind=work")).toHaveLength(2);
    expect(tableRows()).toEqual([]);
    expect(screen.queryByText("BUILD-7")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("its spec keeps the console's rules", () => {
    expect(viewErrors(CHAINS.spec)).toEqual([]);
  });
});

// The built-in delivery view (src/sortyard/console/views/delivery.json, sy-console-view-delivery),
// as the API serves it: opened at /delivery/{project_id}, listRuns fills its two tables and
// getItemThroughput its chart of merges per day.
describe("the built-in delivery view", () => {
  const DELIVERY_VIEW = served({ ...DELIVERY, builtin: true });
  const stay = (over: Record<string, unknown>) => ({
    item_id: "X", title: "x", sequence: 1, state: "admitted", state_kind: "queue", owner: "kernel",
    dispatch: null, attempt: null, entered_at: "2026-12-01T00:00:00Z", left_at: null, deadline: null, ...over,
  });
  // Every stay of the project, as the ledger keeps them: a stay not yet left has left_at null,
  // and a terminal (merged) stay is never left. listRuns filters these as the API does: state=
  // keeps one state, open=true keeps every stay with left_at null (merged ones included), newest first.
  const STAYS = [
    stay({ item_id: "SHIP-1", title: "Shipped change", sequence: 1, entered_at: "2026-12-08T08:00:00Z", left_at: "2026-12-08T10:00:00Z" }),
    stay({ item_id: "SHIP-1", title: "Shipped change", sequence: 3, state: "merged", state_kind: "terminal", owner: null, entered_at: "2026-12-08T10:00:00Z" }),
    stay({ item_id: "SHIP-2", title: "Another shipped change", sequence: 4, state: "merged", state_kind: "terminal", owner: null, entered_at: "2026-12-07T09:00:00Z" }),
    stay({ item_id: "BUILD-7", title: "Being built", sequence: 1, entered_at: "2026-12-09T00:00:00Z", left_at: "2026-12-09T01:00:00Z" }),
    stay({ item_id: "BUILD-7", title: "Being built", sequence: 2, state: "building", state_kind: "work", owner: "worker", dispatch: 4, attempt: 1, entered_at: "2026-12-09T01:00:00Z" }),
  ];
  // getItemThroughput's daily list always holds each of the window's 14 days, zero counts included.
  const daily = (merged: Record<string, number>) =>
    Array.from({ length: 14 }, (_, i) => {
      const date = `2026-12-${String(i + 1).padStart(2, "0")}`;
      return { date, merged: merged[date] ?? 0, withdrawn: 0, escalations: 0, merge_hours_median: null, merge_hours_p90: null };
    });
  type Stay = ReturnType<typeof stay>;
  // `delayMs` answers a read later than the others, by its URL (0: at once).
  function mockDelivery(stays: Stay[], days: unknown[], delayMs: (url: URL) => number = () => 0) {
    // Each binding's read, by its request (path and query: one per binding of the view): the
    // latest request the console made for it, and whether the console has read that response's
    // body. A read made again (React StrictMode runs effects twice; a refresh) replaces the
    // earlier one, so settled() waits for the read the console renders from, not a count.
    const latest = new Map<string, { read: boolean }>();
    // main's settled() as it was, kept to show it returns early (the test below): each answer's
    // cloned body, read by the mock, not by the console.
    const answered: Promise<unknown>[] = [];
    let url = new URL("http://x");
    const reply = (body: unknown, status = 200): Response | Promise<Response> => {
      const r = Response.json(body, { status });
      answered.push(r.clone().text());
      const entry = { read: false };
      latest.set(url.pathname + url.search, entry);
      const json = r.json.bind(r);
      const text = r.text.bind(r);
      const record = <T,>(p: Promise<T>) => (p.then(() => (entry.read = true), () => (entry.read = true)), p);
      r.json = () => record(json());
      r.text = () => record(text());
      const ms = delayMs(url);
      return ms > 0 ? new Promise<Response>((done) => setTimeout(() => done(r), ms)) : r;
    };
    const newest = (rs: Stay[]) => [...rs].sort((x, y) => String(y.entered_at).localeCompare(String(x.entered_at)));
    const fn = mockApi(DELIVERY_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/delivery") return Response.json(DELIVERY_VIEW);
      url = new URL(u, "http://x");
      const q = url.searchParams;
      if (url.pathname === "/v1/workspaces/ws-1/item-throughput") {
        if (q.get("project_id") !== "p1" || q.get("days") !== "14") return reply({ detail: "not the view's read" }, 403);
        return reply({ project_id: "p1", days: 14, window_start: "2026-12-01T00:00:00+00:00", computed_at: "2026-12-14T12:00:00+00:00", window: { merged: 0, merge_hours_median: null, merge_hours_p90: null }, daily: days, hours_by_state: {}, oldest_open: {} });
      }
      if (url.pathname !== "/v1/workspaces/ws-1/runs") return undefined;
      if (q.get("project_id") !== "p1") return reply({ detail: "wrong project" }, 403);
      const state = q.get("state");
      const open = q.get("open");
      const items = stays.filter((s) => (state === null || s.state === state) && (open === null || (s.left_at === null) === (open === "true")));
      return reply({ items: newest(items), next_cursor: null });
    });
    // Resolves only once the console has processed every bound read's response: for each
    // binding, the console read the body of its latest request (not a copy of it), what follows
    // a read (the console's own promise chain and React's render) was flushed, and no binding
    // was read again meanwhile.
    const allRead = () => {
      expect([...latest.keys()]).toHaveLength(DELIVERY.spec.bindings.length);
      expect([...latest.entries()].filter(([, e]) => !e.read).map(([k]) => k)).toEqual([]);
    };
    const settled = async () => {
      await waitFor(allRead, { timeout: 5000 });
      await act(async () => {
        for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
      });
      await waitFor(allRead, { timeout: 5000 });
    };
    const settledAsOnMain = async () => {
      await waitFor(() => expect(answered).toHaveLength(3));
      await act(async () => {
        await Promise.all(answered);
        for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
      });
    };
    return { fn, settled, settledAsOnMain };
  }
  const cellsOf = (table: HTMLElement, header: string) => {
    const heads = within(table).getAllByRole("columnheader").map((h) => h.textContent ?? "");
    const at = heads.findIndex((h) => h.includes(header));
    expect(at).toBeGreaterThanOrEqual(0);
    return within(table)
      .getAllByRole("row")
      .slice(1)
      .map((r) => within(r).getAllByRole("cell")[at].textContent);
  };

  test("/delivery/{project_id} renders the merged items, the open stays and merges per day, rows linking to their items", async () => {
    const { fn, settled } = mockDelivery(STAYS, daily({ "2026-12-07": 1, "2026-12-08": 1 }));
    history.replaceState(null, "", "/console/delivery/p1");
    const { container } = render(<App />);
    expect(await screen.findByText("Merged items")).toBeTruthy();
    const tables = await waitFor(() => {
      const t = screen.getAllByRole("table");
      expect(t).toHaveLength(2);
      expect(within(t[0]).getByText("SHIP-2")).toBeTruthy();
      expect(within(t[1]).getByText("BUILD-7")).toBeTruthy();
      return t;
    });
    await settled();
    const [merged, open] = tables;
    expect(cellsOf(merged, "Item")).toEqual(["SHIP-1", "SHIP-2"]);
    expect(cellsOf(merged, "Title")).toEqual(["Shipped change", "Another shipped change"]);
    expect(cellsOf(merged, "State")).toEqual(["merged", "merged"]);
    expect(cellsOf(merged, "Merged at")).toEqual(["2026-12-08T10:00:00Z", "2026-12-07T09:00:00Z"]);
    // Open stays: every stay not yet left, the merged ones included, newest first.
    expect(cellsOf(open, "Item")).toEqual(["BUILD-7", "SHIP-1", "SHIP-2"]);
    expect(cellsOf(open, "Title")).toEqual(["Being built", "Shipped change", "Another shipped change"]);
    expect(cellsOf(open, "State")).toEqual(["building", "merged", "merged"]);
    expect(cellsOf(open, "Entered")).toEqual(["2026-12-09T01:00:00Z", "2026-12-08T10:00:00Z", "2026-12-07T09:00:00Z"]);
    expect(within(merged).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/items/SHIP-1", "#/items/SHIP-2"]);
    expect(within(open).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/items/BUILD-7", "#/items/SHIP-1", "#/items/SHIP-2"]);
    // The chart of merges per day draws one bar per day with a merge.
    await waitFor(() => expect(container.querySelector(".recharts-bar")).not.toBeNull());
    await waitFor(() => expect(container.querySelectorAll("path.recharts-rectangle").length).toBe(2));
    expect(screen.getByText("Merged", { selector: "figcaption" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    const reads = urls(fn);
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&state=merged");
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&open=true");
    expect(reads).toContain("/v1/workspaces/ws-1/item-throughput?project_id=p1&days=14");
  });

  test("with no data each table shows its empty state, not an error", async () => {
    // As the API answers a project with no stays: both lists empty, and 14 days of zero merges.
    const { fn, settled } = mockDelivery([], daily({}));
    history.replaceState(null, "", "/console/delivery/p1");
    const { container } = render(<App />);
    expect(await screen.findByText("Merged items")).toBeTruthy();
    await settled();
    const reads = urls(fn);
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&state=merged");
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&open=true");
    expect(reads).toContain("/v1/workspaces/ws-1/item-throughput?project_id=p1&days=14");
    // After the reads settled: each table holds only its empty message, and nothing is an error.
    const [merged, open] = screen.getAllByRole("table");
    expect(within(merged).getAllByRole("row").slice(1).map((r) => r.textContent)).toEqual(["No merged items in this project"]);
    expect(within(open).getAllByRole("row").slice(1).map((r) => r.textContent)).toEqual(["No open stays in this project"]);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.textContent).not.toMatch(/HTTP \d|unavailable|cannot be shown/i);
    // The chart plots the 14 days it was given, each at zero: no bar is drawn.
    await waitFor(() => expect(container.querySelector(".recharts-wrapper")).not.toBeNull());
    expect(container.querySelectorAll("path.recharts-rectangle")).toHaveLength(0);
  });

  // settled() waits for every bound read: the open stays' read answers 300 ms after the others,
  // and its rows, not the table's empty placeholder, are what is shown once settled() resolves.
  const openLater = (u: URL) => (u.searchParams.get("open") === "true" ? 300 : 0);
  test("settled() waits for a bound read whose answer arrives later than the others", async () => {
    const { settled } = mockDelivery(STAYS, daily({}), openLater);
    history.replaceState(null, "", "/console/delivery/p1");
    render(<App />);
    expect(await screen.findByText("Merged items")).toBeTruthy();
    await settled();
    const [merged, open] = screen.getAllByRole("table");
    expect(cellsOf(merged, "Item")).toEqual(["SHIP-1", "SHIP-2"]);
    expect(cellsOf(open, "Item")).toEqual(["BUILD-7", "SHIP-1", "SHIP-2"]);
    expect(within(open).queryByText("No open stays in this project")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // The same delayed read, waited for by the console under React StrictMode (every read effect
  // runs twice): settled() still waits for the delayed read the console renders from.
  test("settled() waits for the delayed read when every read is made twice (StrictMode)", async () => {
    const { settled } = mockDelivery(STAYS, daily({}), openLater);
    history.replaceState(null, "", "/console/delivery/p1");
    render(
      <StrictMode>
        <App />
      </StrictMode>,
    );
    expect(await screen.findByText("Merged items")).toBeTruthy();
    await settled();
    const [, open] = screen.getAllByRole("table");
    expect(cellsOf(open, "Item")).toEqual(["BUILD-7", "SHIP-1", "SHIP-2"]);
    expect(within(open).queryByText("No open stays in this project")).toBeNull();
  });

  // main's settled() returned on the answers alone: with the same delayed read, the open stays'
  // table still shows its placeholder once it resolves, so the assertion above fails with it.
  test("main's settled() resolved before the delayed read was shown", async () => {
    const { settled, settledAsOnMain } = mockDelivery(STAYS, daily({}), openLater);
    history.replaceState(null, "", "/console/delivery/p1");
    render(<App />);
    expect(await screen.findByText("Merged items")).toBeTruthy();
    await settledAsOnMain();
    const [, open] = screen.getAllByRole("table");
    expect(within(open).queryByText("No open stays in this project")).not.toBeNull();
    expect(() => expect(cellsOf(open, "Item")).toEqual(["BUILD-7", "SHIP-1", "SHIP-2"])).toThrow();
    await settled();
  });

  test("its spec keeps the console's rules", () => {
    expect(viewErrors(CHAINS.spec)).toEqual([]);
  });
});

// The built-in delivery view (src/sortyard/console/views/delivery.json, sy-console-view-delivery),
// as the API serves it: opened at /delivery/{project_id}, listRuns fills its two tables and
// getItemThroughput its chart of merges per day.
describe("the built-in delivery view", () => {
  const DELIVERY_VIEW = served({ ...DELIVERY, builtin: true });
  const stay = (over: Record<string, unknown>) => ({
    item_id: "X", title: "x", sequence: 1, state: "admitted", state_kind: "queue", owner: "kernel",
    dispatch: null, attempt: null, entered_at: "2026-12-01T00:00:00Z", left_at: null, deadline: null, ...over,
  });
  // Every stay of the project, as the ledger keeps them: a stay not yet left has left_at null,
  // and a terminal (merged) stay is never left. listRuns filters these as the API does: state=
  // keeps one state, open=true keeps every stay with left_at null (merged ones included), newest first.
  const STAYS = [
    stay({ item_id: "SHIP-1", title: "Shipped change", sequence: 1, entered_at: "2026-12-08T08:00:00Z", left_at: "2026-12-08T10:00:00Z" }),
    stay({ item_id: "SHIP-1", title: "Shipped change", sequence: 3, state: "merged", state_kind: "terminal", owner: null, entered_at: "2026-12-08T10:00:00Z" }),
    stay({ item_id: "SHIP-2", title: "Another shipped change", sequence: 4, state: "merged", state_kind: "terminal", owner: null, entered_at: "2026-12-07T09:00:00Z" }),
    stay({ item_id: "BUILD-7", title: "Being built", sequence: 1, entered_at: "2026-12-09T00:00:00Z", left_at: "2026-12-09T01:00:00Z" }),
    stay({ item_id: "BUILD-7", title: "Being built", sequence: 2, state: "building", state_kind: "work", owner: "worker", dispatch: 4, attempt: 1, entered_at: "2026-12-09T01:00:00Z" }),
  ];
  // getItemThroughput's daily list always holds each of the window's 14 days, zero counts included.
  const daily = (merged: Record<string, number>) =>
    Array.from({ length: 14 }, (_, i) => {
      const date = `2026-12-${String(i + 1).padStart(2, "0")}`;
      return { date, merged: merged[date] ?? 0, withdrawn: 0, escalations: 0, merge_hours_median: null, merge_hours_p90: null };
    });
  type Stay = ReturnType<typeof stay>;
  // `delayMs` answers a read later than the others, by its URL (0: at once).
  function mockDelivery(stays: Stay[], days: unknown[], delayMs: (url: URL) => number = () => 0) {
    // Each binding's read, by its request (path and query: one per binding of the view): the
    // latest request the console made for it, and whether the console has read that response's
    // body. A read made again (React StrictMode runs effects twice; a refresh) replaces the
    // earlier one, so settled() waits for the read the console renders from, not a count.
    const latest = new Map<string, { read: boolean }>();
    // main's settled() as it was, kept to show it returns early (the test below): each answer's
    // cloned body, read by the mock, not by the console.
    const answered: Promise<unknown>[] = [];
    let url = new URL("http://x");
    const reply = (body: unknown, status = 200): Response | Promise<Response> => {
      const r = Response.json(body, { status });
      answered.push(r.clone().text());
      const entry = { read: false };
      latest.set(url.pathname + url.search, entry);
      const json = r.json.bind(r);
      const text = r.text.bind(r);
      const record = <T,>(p: Promise<T>) => (p.then(() => (entry.read = true), () => (entry.read = true)), p);
      r.json = () => record(json());
      r.text = () => record(text());
      const ms = delayMs(url);
      return ms > 0 ? new Promise<Response>((done) => setTimeout(() => done(r), ms)) : r;
    };
    const newest = (rs: Stay[]) => [...rs].sort((x, y) => String(y.entered_at).localeCompare(String(x.entered_at)));
    const fn = mockApi(DELIVERY_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/delivery") return Response.json(DELIVERY_VIEW);
      url = new URL(u, "http://x");
      const q = url.searchParams;
      if (url.pathname === "/v1/workspaces/ws-1/item-throughput") {
        if (q.get("project_id") !== "p1" || q.get("days") !== "14") return reply({ detail: "not the view's read" }, 403);
        return reply({ project_id: "p1", days: 14, window_start: "2026-12-01T00:00:00+00:00", computed_at: "2026-12-14T12:00:00+00:00", window: { merged: 0, merge_hours_median: null, merge_hours_p90: null }, daily: days, hours_by_state: {}, oldest_open: {} });
      }
      if (url.pathname !== "/v1/workspaces/ws-1/runs") return undefined;
      if (q.get("project_id") !== "p1") return reply({ detail: "wrong project" }, 403);
      const state = q.get("state");
      const open = q.get("open");
      const items = stays.filter((s) => (state === null || s.state === state) && (open === null || (s.left_at === null) === (open === "true")));
      return reply({ items: newest(items), next_cursor: null });
    });
    // Resolves only once the console has processed every bound read's response: for each
    // binding, the console read the body of its latest request (not a copy of it), what follows
    // a read (the console's own promise chain and React's render) was flushed, and no binding
    // was read again meanwhile.
    const allRead = () => {
      expect([...latest.keys()]).toHaveLength(DELIVERY.spec.bindings.length);
      expect([...latest.entries()].filter(([, e]) => !e.read).map(([k]) => k)).toEqual([]);
    };
    const settled = async () => {
      await waitFor(allRead, { timeout: 5000 });
      await act(async () => {
        for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
      });
      await waitFor(allRead, { timeout: 5000 });
    };
    const settledAsOnMain = async () => {
      await waitFor(() => expect(answered).toHaveLength(3));
      await act(async () => {
        await Promise.all(answered);
        for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 0));
      });
    };
    return { fn, settled, settledAsOnMain };
  }
  const cellsOf = (table: HTMLElement, header: string) => {
    const heads = within(table).getAllByRole("columnheader").map((h) => h.textContent ?? "");
    const at = heads.findIndex((h) => h.includes(header));
    expect(at).toBeGreaterThanOrEqual(0);
    return within(table)
      .getAllByRole("row")
      .slice(1)
      .map((r) => within(r).getAllByRole("cell")[at].textContent);
  };

  test("/delivery/{project_id} renders the merged items, the open stays and merges per day, rows linking to their items", async () => {
    const { fn, settled } = mockDelivery(STAYS, daily({ "2026-12-07": 1, "2026-12-08": 1 }));
    history.replaceState(null, "", "/console/delivery/p1");
    const { container } = render(<App />);
    expect(await screen.findByText("Merged items")).toBeTruthy();
    const tables = await waitFor(() => {
      const t = screen.getAllByRole("table");
      expect(t).toHaveLength(2);
      expect(within(t[0]).getByText("SHIP-2")).toBeTruthy();
      expect(within(t[1]).getByText("BUILD-7")).toBeTruthy();
      return t;
    });
    await settled();
    const [merged, open] = tables;
    expect(cellsOf(merged, "Item")).toEqual(["SHIP-1", "SHIP-2"]);
    expect(cellsOf(merged, "Title")).toEqual(["Shipped change", "Another shipped change"]);
    expect(cellsOf(merged, "State")).toEqual(["merged", "merged"]);
    expect(cellsOf(merged, "Merged at")).toEqual(["2026-12-08T10:00:00Z", "2026-12-07T09:00:00Z"]);
    // Open stays: every stay not yet left, the merged ones included, newest first.
    expect(cellsOf(open, "Item")).toEqual(["BUILD-7", "SHIP-1", "SHIP-2"]);
    expect(cellsOf(open, "Title")).toEqual(["Being built", "Shipped change", "Another shipped change"]);
    expect(cellsOf(open, "State")).toEqual(["building", "merged", "merged"]);
    expect(cellsOf(open, "Entered")).toEqual(["2026-12-09T01:00:00Z", "2026-12-08T10:00:00Z", "2026-12-07T09:00:00Z"]);
    expect(within(merged).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/items/SHIP-1", "#/items/SHIP-2"]);
    expect(within(open).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/items/BUILD-7", "#/items/SHIP-1", "#/items/SHIP-2"]);
    // The chart of merges per day draws one bar per day with a merge.
    await waitFor(() => expect(container.querySelector(".recharts-bar")).not.toBeNull());
    await waitFor(() => expect(container.querySelectorAll("path.recharts-rectangle").length).toBe(2));
    expect(screen.getByText("Merged", { selector: "figcaption" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    const reads = urls(fn);
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&state=merged");
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&open=true");
    expect(reads).toContain("/v1/workspaces/ws-1/item-throughput?project_id=p1&days=14");
  });

  test("with no data each table shows its empty state, not an error", async () => {
    // As the API answers a project with no stays: both lists empty, and 14 days of zero merges.
    const { fn, settled } = mockDelivery([], daily({}));
    history.replaceState(null, "", "/console/delivery/p1");
    const { container } = render(<App />);
    expect(await screen.findByText("Merged items")).toBeTruthy();
    await settled();
    const reads = urls(fn);
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&state=merged");
    expect(reads).toContain("/v1/workspaces/ws-1/runs?project_id=p1&open=true");
    expect(reads).toContain("/v1/workspaces/ws-1/item-throughput?project_id=p1&days=14");
    // After the reads settled: each table holds only its empty message, and nothing is an error.
    const [merged, open] = screen.getAllByRole("table");
    expect(within(merged).getAllByRole("row").slice(1).map((r) => r.textContent)).toEqual(["No merged items in this project"]);
    expect(within(open).getAllByRole("row").slice(1).map((r) => r.textContent)).toEqual(["No open stays in this project"]);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.textContent).not.toMatch(/HTTP \d|unavailable|cannot be shown/i);
    // The chart plots the 14 days it was given, each at zero: no bar is drawn.
    await waitFor(() => expect(container.querySelector(".recharts-wrapper")).not.toBeNull());
    expect(container.querySelectorAll("path.recharts-rectangle")).toHaveLength(0);
  });

  // settled() waits for every bound read: the open stays' read answers 300 ms after the others,
  // and its rows, not the table's empty placeholder, are what is shown once settled() resolves.
  test("settled() waits for a bound read whose answer arrives later than the others", async () => {
    const { settled } = mockDelivery(STAYS, daily({}), (u) => (u.searchParams.get("open") === "true" ? 300 : 0));
    history.replaceState(null, "", "/console/delivery/p1");
    render(<App />);
    expect(await screen.findByText("Merged items")).toBeTruthy();
    await settled();
    const [merged, open] = screen.getAllByRole("table");
    expect(cellsOf(merged, "Item")).toEqual(["SHIP-1", "SHIP-2"]);
    expect(cellsOf(open, "Item")).toEqual(["BUILD-7", "SHIP-1", "SHIP-2"]);
    expect(within(open).queryByText("No open stays in this project")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("its spec keeps the console's rules", () => {
    expect(viewErrors(DELIVERY.spec)).toEqual([]);
  });
});

// The built-in overview view (src/sortyard/console/views/overview.json, sy-console-view-overview):
// opened at /overview/{project_id}, its four bindings fill the projects table, the tiles and the
// tables of items awaiting a decision and waiting on a person.
describe("the built-in overview view", () => {
  const OVERVIEW_VIEW = served({ ...OVERVIEW, builtin: true });
  const item = (over: Record<string, unknown>) => ({
    id: "X", title: "x", milestone_id: null, lane: "python", repository: "o/r", state: "decision", state_kind: "decision", entered_at: "2026-12-01T00:00:00Z", ...over,
  });
  const SEEDED = {
    projects: [
      { project_id: "p1", counts: { queue: 3, work: 2, need: 1, decision: 4, terminal: 9 } },
      { project_id: "p2", counts: { queue: 0, work: 5, need: 0, decision: 0, terminal: 1 } },
    ],
    merged: 7,
    oldest: {
      queue: { item_id: "Q-1", state: "admitted", entered_at: "2026-12-08T00:00:00Z", age_seconds: 90000 },
      work: { item_id: "W-1", state: "building", entered_at: "2026-12-08T12:00:00Z", age_seconds: 43200 },
      need: { item_id: "N-1", state: "escalated", entered_at: "2026-12-07T00:00:00Z", age_seconds: 172800 },
      decision: { item_id: "D-1", state: "decision", entered_at: "2026-12-06T00:00:00Z", age_seconds: 259200 },
    } as Record<string, unknown>,
    items: [
      item({ id: "D-1", title: "Pick a design", state: "decision", state_kind: "decision", lane: "web", entered_at: "2026-12-06T00:00:00Z" }),
      item({ id: "N-1", title: "Needs a key", state: "escalated", state_kind: "need", lane: "python", entered_at: "2026-12-07T00:00:00Z" }),
      item({ id: "D-2", title: "Choose a name", state: "decision", state_kind: "decision", lane: "python", entered_at: "2026-12-08T06:00:00Z" }),
      item({ id: "W-1", title: "Being built", state: "building", state_kind: "work", entered_at: "2026-12-08T12:00:00Z" }),
    ],
  };
  // The four binding reads, as the console makes them for /overview/p1.
  const BOUND = [
    "/v1/workspaces/ws-1/item-projects",
    "/v1/workspaces/ws-1/item-throughput?project_id=p1&days=1",
    "/v1/workspaces/ws-1/projects/p1/items?state_kind=decision",
    "/v1/workspaces/ws-1/projects/p1/items?state_kind=need",
  ];
  const EMPTY = { projects: [], merged: 0, oldest: {}, items: [] };
  type Data = typeof SEEDED;
  // The API as the view reads it. `answer` changes what every later read returns; `answeredWith`
  // lists the bound URLs answered with a given data set.
  function mockOverview(first: Data) {
    let data = first;
    const answered: { url: string; data: Data }[] = [];
    const fn = mockApi(OVERVIEW_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/overview") return Response.json(OVERVIEW_VIEW);
      const url = new URL(u, "http://x");
      const q = url.searchParams;
      if (BOUND.includes(u)) answered.push({ url: u, data });
      if (url.pathname === "/v1/workspaces/ws-1/item-projects") return Response.json({ items: data.projects });
      if (url.pathname === "/v1/workspaces/ws-1/item-throughput") {
        if (q.get("project_id") !== "p1" || q.get("days") !== "1") return Response.json({ detail: "not the view's read" }, { status: 403 });
        return Response.json({
          project_id: "p1", days: 1, window_start: "2026-12-09T00:00:00+00:00", computed_at: "2026-12-09T12:00:00+00:00",
          window: { merged: data.merged, merge_hours_median: null, merge_hours_p90: null },
          daily: [{ date: "2026-12-09", merged: data.merged, withdrawn: 0, escalations: 0, merge_hours_median: null, merge_hours_p90: null }],
          hours_by_state: {}, oldest_open: data.oldest,
        });
      }
      if (url.pathname === "/v1/workspaces/ws-1/projects/p1/items") {
        const kind = q.get("state_kind");
        return Response.json({ items: data.items.filter((i) => kind === null || i.state_kind === kind), next_cursor: null });
      }
      return undefined;
    });
    const answer = (next: Data) => void (data = next);
    const answeredWith = (d: Data) => new Set(answered.filter((a) => a.data === d).map((a) => a.url));
    return { fn, answer, answeredWith };
  }
  const cellsOf = (table: HTMLElement, header: string) => {
    const heads = within(table).getAllByRole("columnheader").map((h) => h.textContent ?? "");
    const at = heads.findIndex((h) => h.includes(header));
    expect(at).toBeGreaterThanOrEqual(0);
    return within(table)
      .getAllByRole("row")
      .slice(1)
      .map((r) => within(r).getAllByRole("cell")[at].textContent);
  };
  const stat = (label: string) => screen.getByText(label).parentElement as HTMLElement;
  const LABELS = {
    queue: "Oldest open item in the queue",
    work: "Oldest open item in work",
    need: "Oldest open item waiting on a person",
    decision: "Oldest open item awaiting a decision",
  };
  const AGE = "Seconds in its state";
  // A kind's tile: the card holding its oldest item, that item's state and its age together.
  const tile = (kind: keyof typeof LABELS) => {
    const card = stat(LABELS[kind]).closest(".rounded-lg.border");
    expect(card).not.toBeNull();
    return card as HTMLElement;
  };
  const bodyRows = (table: HTMLElement) => within(table).getAllByRole("row").slice(1).map((r) => r.textContent);

  // What the seeded reads show once the console applied all four of them: every assertion names
  // a value only its own read's answer carries, so this holds only after each was applied.
  function expectSeeded() {
    const tables = screen.getAllByRole("table");
    expect(tables).toHaveLength(3);
    const [projects, decision, need] = tables;
    expect(cellsOf(projects, "Project")).toEqual(["p1", "p2"]);
    expect(cellsOf(projects, "Queue")).toEqual(["3", "0"]);
    expect(cellsOf(projects, "Work")).toEqual(["2", "5"]);
    expect(cellsOf(projects, "Need")).toEqual(["1", "0"]);
    expect(cellsOf(projects, "Decision")).toEqual(["4", "0"]);
    expect(within(projects).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/overview/p1", "#/overview/p2"]);
    // The tiles: today's merges, and each kind's oldest open item with its state and age, in one tile.
    expect(stat("Merged today (UTC)").textContent).toBe("Merged today (UTC)7");
    for (const [kind, id, state, age] of [
      ["queue", "Q-1", "admitted", "90000"],
      ["work", "W-1", "building", "43200"],
      ["need", "N-1", "escalated", "172800"],
      ["decision", "D-1", "decision", "259200"],
    ] as const)
      expect(tile(kind).textContent).toBe(`${LABELS[kind]}${id}${state}${AGE}${age}`);
    // The decision and need tables: the project's items of that kind, rows linking to the item.
    expect(cellsOf(decision, "Item")).toEqual(["D-1", "D-2"]);
    expect(cellsOf(decision, "Title")).toEqual(["Pick a design", "Choose a name"]);
    expect(cellsOf(decision, "State")).toEqual(["decision", "decision"]);
    expect(cellsOf(decision, "Lane")).toEqual(["web", "python"]);
    expect(cellsOf(decision, "Entered")).toEqual(["2026-12-06T00:00:00Z", "2026-12-08T06:00:00Z"]);
    expect(within(decision).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/items/D-1", "#/items/D-2"]);
    expect(cellsOf(need, "Item")).toEqual(["N-1"]);
    expect(cellsOf(need, "Title")).toEqual(["Needs a key"]);
    expect(cellsOf(need, "State")).toEqual(["escalated"]);
    expect(cellsOf(need, "Lane")).toEqual(["python"]);
    expect(cellsOf(need, "Entered")).toEqual(["2026-12-07T00:00:00Z"]);
    expect(within(need).getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/items/N-1"]);
  }

  test("/overview/{project_id} renders the projects' counts, the tiles and both tables, rows linking where stated", async () => {
    const { answeredWith } = mockOverview(SEEDED);
    history.replaceState(null, "", "/console/overview/p1");
    const { container } = render(<App />);
    expect(await screen.findByText("Open items by project")).toBeTruthy();
    // Waits until what is on screen is every seeded read applied (each value is its read's own).
    await waitFor(expectSeeded);
    expect([...answeredWith(SEEDED)].sort()).toEqual([...BOUND].sort());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.textContent).not.toContain("W-1Being built");
  });

  test("with no data each table and each tile shows its empty state, not an error", async () => {
    // The first reads answer the seeded data; every refresh after them answers no data. The
    // empty states are then what the empty answers, once applied, show: the seeded rows and
    // values they replace are gone, so no empty state can be the view before an answer landed.
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    const { answer, answeredWith } = mockOverview(SEEDED);
    history.replaceState(null, "", "/console/overview/p1");
    const { container } = render(<App />);
    await waitFor(expectSeeded);
    answer(EMPTY);
    // Every binding refreshes within 60 s (30 s for the tables, 60 s for the tiles).
    await act(async () => void vi.advanceTimersByTime(60000));
    await waitFor(() => {
      expect([...answeredWith(EMPTY)].sort()).toEqual([...BOUND].sort());
      const [projects, decision, need] = screen.getAllByRole("table");
      expect(bodyRows(projects)).toEqual(["No projects with items yet"]);
      expect(bodyRows(decision)).toEqual(["No items waiting on a decision"]);
      expect(bodyRows(need)).toEqual(["No items waiting on a person"]);
      // Each tile: its labels alone (nothing open of that kind), and no merge today.
      expect(stat("Merged today (UTC)").textContent).toBe("Merged today (UTC)0");
      for (const kind of ["queue", "work", "need", "decision"] as const) expect(tile(kind).textContent).toBe(`${LABELS[kind]}${AGE}`);
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.textContent).not.toMatch(/HTTP \d|unavailable|cannot be shown/i);
  });

  test("its spec keeps the console's rules", () => {
    expect(viewErrors(OVERVIEW.spec)).toEqual([]);
  });
});

// The built-in requests view (src/sortyard/console/views/requests.json,
// sy-console-view-requests), as the API serves it: opened at its own route, its listBacklog
// and listItems bindings fill its two tables.
describe("the built-in requests view", () => {
  const REQUESTS_VIEW = served({ ...REQUESTS, builtin: true });
  const BACKLOG = [
    { id: "ask-top", project_id: "p1", title: "Asked first", rank: 1, state: "open", item_id: null },
    { id: "ask-next", project_id: "p1", title: "Asked next", rank: 2, state: "open", item_id: null },
    { id: "ask-gone", project_id: "p1", title: "Dropped ask", rank: 7, state: "dropped", item_id: null },
  ];
  const ITEMS = [
    { id: "REQ-1", title: "Being built", milestone_id: null, lane: "l", repository: "o/r", state: "building", state_kind: "work", entered_at: "2026-12-09T01:00:00Z" },
    { id: "REQ-2", title: "Merged one", milestone_id: null, lane: "l", repository: "o/r", state: "merged", state_kind: "terminal", entered_at: "2026-12-08T23:00:00Z" },
  ];
  function mockRequests(backlog: unknown[], items: unknown[]) {
    return mockApi(REQUESTS_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/requests") return Response.json(REQUESTS_VIEW);
      const m = /^\/v1\/workspaces\/ws-1\/projects\/([^/?]+)\/(backlog|items)(\?|$)/.exec(u);
      if (!m) return undefined;
      if (m[1] !== "p1") return Response.json({ detail: "wrong project" }, { status: 403 });
      return Response.json({ items: m[2] === "backlog" ? backlog : items, next_cursor: null });
    });
  }

  test("/requests/{project_id} renders the backlog and every item, each item row linking to its item", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-09T02:00:00Z"));
    const fn = mockRequests(BACKLOG, ITEMS);
    history.replaceState(null, "", "/console/requests/p1");
    render(<App />);
    expect(await screen.findByText("Backlog")).toBeTruthy();
    const tables = await waitFor(() => {
      const t = screen.getAllByRole("table");
      expect(t).toHaveLength(2);
      expect(within(t[0]).getByText("ask-top")).toBeTruthy();
      expect(within(t[1]).getByText("REQ-2")).toBeTruthy();
      return t;
    });
    const backlog = within(tables[0]);
    for (const h of ["Rank", "Entry", "Title", "State"]) expect(backlog.getByText(h)).toBeTruthy();
    const backlogRows = backlog.getAllByRole("row").slice(1).map((r) => Array.from(r.querySelectorAll("td")).map((c) => c.textContent));
    expect(backlogRows).toEqual([
      ["1", "ask-top", "Asked first", "open"],
      ["2", "ask-next", "Asked next", "open"],
      ["7", "ask-gone", "Dropped ask", "dropped"],
    ]);
    expect(backlog.queryAllByRole("link")).toHaveLength(0);
    const items = within(tables[1]);
    for (const h of ["Item", "Title", "State", "Entered"]) expect(items.getByText(h)).toBeTruthy();
    const itemRows = items.getAllByRole("row").slice(1).map((r) => Array.from(r.querySelectorAll("td")).map((c) => c.textContent));
    expect(itemRows).toEqual([
      ["REQ-1", "Being built", "building", "1h"],
      ["REQ-2", "Merged one", "merged", "3h"],
    ]);
    expect(items.getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/items/REQ-1", "#/items/REQ-2"]);
    expect(screen.queryByRole("alert")).toBeNull();
    const reads = urls(fn).filter((u) => u.includes("/projects/"));
    expect(reads).toContain("/v1/workspaces/ws-1/projects/p1/backlog");
    expect(reads).toContain("/v1/workspaces/ws-1/projects/p1/items");
  });

  test("with no backlog and no items it shows the empty states, not an error", async () => {
    mockRequests([], []);
    history.replaceState(null, "", "/console/requests/p1");
    render(<App />);
    expect(await screen.findByText("Nothing in this project's backlog")).toBeTruthy();
    expect(await screen.findByText("No items in this project")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  // listItems answers 50 rows a page and the console reads 20 pages at a time: a project with
  // more items than that says so, and the viewer reads on from the kept cursor through the same
  // GET read until every item is on screen; a refresh keeps the pages they reached. The backlog
  // (listBacklog) is cut and read on the same way.
  test("past the page limit the viewer reads on from the kept cursor until every row is shown", async () => {
    const TOTAL = 2001;
    // Thousands of rows render slowly beside the rest of the suite.
    const LONG = { timeout: 20_000 };
    const row = (k: number) => ({ ...ITEMS[0], id: `REQ-${k}`, title: `Item ${k}` });
    const ask = (k: number) => ({ ...BACKLOG[0], id: `ask-${k}`, rank: k });
    const page = (u: string, mk: (k: number) => unknown, total: number) => {
      const at = Number(new URL(u, "http://x").searchParams.get("cursor") ?? "0");
      const end = Math.min(at + 50, total);
      return Response.json({ items: Array.from({ length: end - at }, (_, k) => mk(at + k)), next_cursor: end < total ? String(end) : null });
    };
    const fn = mockApi(REQUESTS_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/requests") return Response.json(REQUESTS_VIEW);
      const m = /^\/v1\/workspaces\/ws-1\/projects\/([^/?]+)\/(backlog|items)(\?|$)/.exec(u);
      if (!m) return undefined;
      if (m[1] !== "p1") return Response.json({ detail: "wrong project" }, { status: 403 });
      return m[2] === "items" ? page(u, row, TOTAL) : page(u, ask, 1001);
    });
    history.replaceState(null, "", "/console/requests/p1");
    render(<App />);
    const notice = (path: string) => screen.queryAllByRole("status").find((n) => n.getAttribute("data-binding") === path);
    const more = (path: string) => within(notice(path)!.parentElement!).getByRole("button");
    // The table itself shows 500 rows at a time: every row it holds is shown before counting.
    const itemLinks = () => {
      const t = within(screen.getAllByRole("table")[1]);
      for (let b = t.queryByText("show more rows"); b; b = t.queryByText("show more rows")) fireEvent.click(b);
      return t.getAllByRole("link");
    };
    await waitFor(() => expect(itemLinks()).toHaveLength(1000), LONG);
    expect(notice("/items")?.textContent).toMatch(/more rows than the first 20 pages/);
    expect(notice("/backlog")?.textContent).toMatch(/more rows than the first 20 pages/);
    // Reading on: the next 20 pages, from the cursor the first read kept.
    fireEvent.click(more("/items"));
    await waitFor(() => expect(itemLinks()).toHaveLength(2000), LONG);
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/projects/p1/items?cursor=1000");
    expect(notice("/items")?.textContent).toMatch(/more rows than the first 40 pages/);
    fireEvent.click(more("/items"));
    await waitFor(() => expect(itemLinks()).toHaveLength(TOTAL), LONG);
    expect(notice("/items")).toBeUndefined();
    expect(within(screen.getAllByRole("table")[1]).getByText("REQ-2000").closest("a")?.getAttribute("href")).toBe("#/items/REQ-2000");
    // The backlog reads on the same way.
    fireEvent.click(more("/backlog"));
    await waitFor(() => {
      const t = within(screen.getAllByRole("table")[0]);
      for (let b = t.queryByText("show more rows"); b; b = t.queryByText("show more rows")) fireEvent.click(b);
      expect(t.getByText("ask-1000")).toBeTruthy();
    }, LONG);
    expect(notice("/backlog")).toBeUndefined();
    expect(screen.queryByRole("alert")).toBeNull();
  }, 60_000);

  test("its spec keeps the console's rules", () => {
    expect(viewErrors(REQUESTS.spec)).toEqual([]);
  });
});

// The built-in item view (src/sortyard/console/views/item.json, sy-console-view-chain-v2), as the
// API serves it: opened at /items/<id>, where Board cards link, its getItem, listItemRuns,
// getItemFindings and listEvalRuns bindings show the item's chain. The fake API answers with
// item-view.fixture.json: replies in the shape the served reads give (the stays and rounds of an
// item run through the real workflow and API), each checked to be a valid 200 of its read in
// spec/openapi.json by tests/test_console_item_view_fixture.py. A check's pull request and checks
// are on the stay it led to (`detail.pull`, as the GitHub adapter records it); a review's verdict
// is the stay's served `verdict`.
describe("the built-in item view", () => {
  const ITEM_VIEW = served({ ...ITEM, builtin: true });
  const SERVED = ITEM_FIXTURE as unknown as {
    getItem: Record<string, unknown>;
    listItemRuns: { items: Array<Record<string, unknown>> };
    getItemFindings: Record<string, unknown>;
    listEvalRuns: { items: unknown[]; next_cursor: null };
  };
  const STAYS = SERVED.listItemRuns.items;

  function mockItem(o: { stays?: unknown[]; findings?: unknown; evals?: unknown[] } = {}) {
    return mockApi(ITEM_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/item") return Response.json(ITEM_VIEW);
      if (u === "/v1/workspaces/ws-1/items/SY-7") return Response.json(SERVED.getItem);
      if (u === "/v1/workspaces/ws-1/items/SY-7/runs") return Response.json({ items: o.stays ?? STAYS });
      if (u === "/v1/workspaces/ws-1/items/SY-7/findings") return Response.json(o.findings ?? SERVED.getItemFindings);
      if (u === "/v1/workspaces/ws-1/eval-runs?subject_ref=SY-7") return Response.json({ items: o.evals ?? SERVED.listEvalRuns.items, next_cursor: null });
      return undefined;
    });
  }
  // The chain: the Timeline the view renders.
  const chainOf = () => document.querySelector("sortyard-console-timeline") as HTMLElement;
  const shown = (v: unknown) => (v === null || v === undefined ? "not recorded" : String(v));

  test("CASE 1: /items/<id> shows the item's header and one Timeline entry per stay, the current one running", async () => {
    const fn = mockItem();
    history.replaceState(null, "", "/console/items/SY-7");
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Ship the chain view" })).toBeTruthy();
    // The view is served whole (every ConsoleView field, nothing else) and read by its own id.
    expect(Object.keys(ITEM_VIEW).sort()).toEqual(VIEW_KEYS);
    expect(urls(fn).filter((u) => /\/views\/[^/?]+$/.test(u))).toEqual(["/v1/workspaces/ws-1/views/item"]);
    await waitFor(() => expect(within(chainOf()).getAllByText("Stay", { selector: "dt" })).toHaveLength(STAYS.length));
    const stat = (label: string) => screen.getAllByText(label, { selector: "span" })[0].parentElement?.textContent;
    expect(stat("Item")).toBe("ItemSY-7");
    expect(stat("Project")).toBe("Projectp1");
    expect(stat("State")).toBe("Statefixing");
    expect(stat("Owner")).toBe("Ownerexecutor");
    expect(stat("Reason")).toBe("Reasonfix-in-progress");
    expect(stat("Blocked by")).toBe("Blocked bySY-3, SY-4");
    expect(stat("Blocks")).toBe("BlocksSY-9");
    // One entry per stay, in sequence order: its state, entered and left, owner, cause, dispatch and attempt.
    const chain = chainOf();
    const field = (label: string) => within(chain).getAllByText(label, { selector: "dt" }).map((dt) => dt.nextElementSibling?.textContent);
    expect(field("Stay")).toEqual(STAYS.map((s) => String(s.sequence)));
    expect(field("Owner")).toEqual(STAYS.map((s) => shown(s.owner)));
    expect(field("Cause")).toEqual(STAYS.map((s) => shown(s.cause)));
    expect(field("Dispatch")).toEqual(STAYS.map((s) => shown(s.dispatch)));
    expect(field("Attempt")).toEqual(STAYS.map((s) => shown(s.attempt)));
    const text = chain.textContent ?? "";
    let from = 0;
    for (const s of STAYS) {
      // Each stay's state, then when it was entered and when it left, in that order.
      for (const part of [String(s.state), `started: ${s.entered_at}`, `ended: ${shown(s.left_at)}`]) {
        const at = text.indexOf(part, from);
        expect(at, `${part} of stay ${s.sequence}`).toBeGreaterThanOrEqual(0);
        from = at + part.length;
      }
    }
    // Done where the stay has left, running where it has not (the current stay).
    expect(within(chain).getAllByText(/^(done|running)$/).map((b) => b.textContent)).toEqual(
      STAYS.map((s) => (s.left_at === null ? "running" : "done")),
    );
    expect(STAYS.at(-1)?.left_at).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("CASE 2: a stay's pull request is a link with its checks and verdict; a stay without them shows not recorded", async () => {
    mockItem();
    history.replaceState(null, "", "/console/items/SY-7");
    render(<App />);
    const chain = await waitFor(() => {
      const c = chainOf();
      expect(within(c).getAllByText("Pull request", { selector: "dt" })).toHaveLength(STAYS.length);
      return c;
    });
    const values = (label: string) => within(chain).getAllByText(label, { selector: "dt" }).map((dt) => dt.nextElementSibling as HTMLElement);
    // The review of the checked head (stay 5) holds what the check recorded: the pull request and checks.
    const at = STAYS.findIndex((s) => (s.detail as Record<string, unknown>).pull !== undefined);
    expect(STAYS[at].state).toBe("reviewing");
    const pulls = values("Pull request");
    expect(pulls.map((d) => d.textContent)).toEqual(STAYS.map((_, i) => (i === at ? "#12" : "not recorded")));
    expect(pulls[at].querySelector("a")?.getAttribute("href")).toBe("https://github.com/sortyard/sortyard/pull/12");
    expect(pulls.filter((d) => d.querySelector("a") !== null)).toHaveLength(1);
    expect(values("Checks").map((d) => d.textContent)).toEqual(STAYS.map((_, i) => (i === at ? "test, lint" : "not recorded")));
    // Its verdict is the one served for that review (the worker's outcome, as getItemFindings reads it).
    expect(values("Verdict").map((d) => d.textContent)).toEqual(STAYS.map((_, i) => (i === at ? "findings" : "not recorded")));
  });

  test("CASE 3: the review rounds and the item's eval runs; an item with none shows the empty notes, not an error", async () => {
    const fn = mockItem();
    history.replaceState(null, "", "/console/items/SY-7");
    render(<App />);
    const tables = await waitFor(() => {
      const t = screen.getAllByRole("table");
      expect(t).toHaveLength(2);
      expect(within(t[1]).getByText("eval-tone")).toBeTruthy();
      return t;
    });
    const rounds = within(tables[0]).getAllByRole("row").slice(1).map((r) => Array.from(r.querySelectorAll("td")).map((c) => c.textContent));
    expect(rounds).toEqual([["1", "review", "findings", "1", "2026-12-17T01:50:00Z"]]);
    const evals = within(tables[1]).getAllByRole("row").slice(1).map((r) => Array.from(r.querySelectorAll("td")).map((c) => c.textContent));
    expect(evals).toEqual([["eval-tone", "1.0.0", "pass", "2026-12-17T01:40:00Z"]]);
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/eval-runs?subject_ref=SY-7");
    cleanup();

    mockItem({ stays: [], findings: { item_id: "SY-7", open: null, rounds: [] }, evals: [] });
    history.replaceState(null, "", "/console/items/SY-7");
    render(<App />);
    expect(await screen.findByText("No review rounds for this item")).toBeTruthy();
    expect(await screen.findByText("No eval runs for this item")).toBeTruthy();
    expect(await screen.findByText("No stays recorded for this item")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("its spec keeps the console's rules", () => {
    expect(viewErrors(ITEM.spec)).toEqual([]);
  });
});

// The built-in evals view (src/sortyard/console/views/evals.json, sy-console-view-evals-v2): the
// workspace's eval runs from listEvalRuns at /evals. The fake API answers with
// evals-view.fixture.json, held to listEvalRuns' 200 contract by tests/test_api_views.py.
describe("the built-in evals view", () => {
  const EVALS_VIEW = served({ ...EVALS, builtin: true });
  const RUNS = (EVALS_FIXTURE as unknown as { listEvalRuns: { items: unknown[] } }).listEvalRuns.items;
  function mockEvals(items: unknown[]) {
    return mockApi(EVALS_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/evals") return Response.json(EVALS_VIEW);
      if (u.startsWith("/v1/workspaces/ws-1/eval-runs")) return Response.json({ items, next_cursor: null });
      return undefined;
    });
  }
  const cells = () =>
    within(screen.getByRole("table"))
      .getAllByRole("row")
      .slice(1)
      .map((r) => Array.from(r.querySelectorAll("td")).map((c) => c.textContent));

  test("CASE 1: /evals shows one row per run, each subject linking to its item", async () => {
    const fn = mockEvals(RUNS);
    history.replaceState(null, "", "/console/evals");
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Eval runs" })).toBeTruthy();
    await waitFor(() => expect(cells()).toHaveLength(RUNS.length));
    // The view is served whole and read by its own id.
    expect(Object.keys(EVALS_VIEW).sort()).toEqual(VIEW_KEYS);
    expect(urls(fn).filter((u) => /\/views\/[^/?]+$/.test(u))).toEqual(["/v1/workspaces/ws-1/views/evals"]);
    const table = within(screen.getByRole("table"));
    for (const h of ["Eval", "Version", "Subject", "Verdict", "Score", "Absent reason", "Ran"]) expect(table.getByText(h)).toBeTruthy();
    expect(cells()).toEqual([
      ["eval-review-green", "1.2.0", "ITEM-7", "pass", "0.92", "", "2026-12-17T10:00:00Z"],
      ["eval-deploy-green", "2.0.0", "ITEM-8", "absent", "", "no deploy observed", "2026-12-17T09:00:00Z"],
      ["eval-review-green", "1.2.0", "ITEM-9", "fail", "", "", "2026-12-17T08:00:00Z"],
    ]);
    expect(table.getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(["#/items/ITEM-7", "#/items/ITEM-8", "#/items/ITEM-9"]);
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/eval-runs");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("CASE 2: a run with verdict absent shows its absent reason; a run without a score shows it empty", async () => {
    mockEvals(RUNS);
    history.replaceState(null, "", "/console/evals");
    render(<App />);
    await waitFor(() => expect(cells()).toHaveLength(RUNS.length));
    const bySubject = Object.fromEntries(cells().map((r) => [r[2], r]));
    expect(bySubject["ITEM-8"]).toEqual(["eval-deploy-green", "2.0.0", "ITEM-8", "absent", "", "no deploy observed", "2026-12-17T09:00:00Z"]);
    expect(bySubject["ITEM-9"][4]).toBe("");
    expect(bySubject["ITEM-7"][4]).toBe("0.92");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("CASE 2: no runs shows the empty note, not an error", async () => {
    // The first read fails; the console shows its error in the view, with no rows and no empty
    // note. The refresh (every 60 s) answers no runs: the error goes and the view's own table shows
    // the empty note, so the note is the console's reading of that answer.
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    let failing = true;
    const fn = mockApi(EVALS_VIEW, (u) => {
      if (u === "/v1/workspaces/ws-1/views/evals") return Response.json(EVALS_VIEW);
      if (u === "/v1/workspaces/ws-1/eval-runs")
        return failing
          ? Response.json({ type: "about:blank", title: "Service Unavailable", status: 503, detail: "eval store down" }, { status: 503 })
          : Response.json({ items: [], next_cursor: null });
      return undefined;
    });
    history.replaceState(null, "", "/console/evals");
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Eval runs" })).toBeTruthy();
    const alert = await screen.findByRole("alert");
    expect(alert.getAttribute("data-binding")).toBe("/runs");
    expect(screen.queryByText("No eval runs in this workspace")).toBeNull();
    const reads = urls(fn).filter((u) => u === "/v1/workspaces/ws-1/eval-runs").length;
    failing = false;
    await act(async () => void vi.advanceTimersByTime(60_000));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(urls(fn).filter((u) => u === "/v1/workspaces/ws-1/eval-runs").length).toBeGreaterThan(reads);
    expect(await screen.findByText("No eval runs in this workspace")).toBeTruthy();
    // The note sits in the view's own table (connected to its root), the table's only body row.
    expect(cells()).toEqual([["No eval runs in this workspace"]]);
    expect(within(screen.getByRole("table")).queryAllByRole("link")).toEqual([]);
    expect(screen.getByRole("heading", { name: "Eval runs" })).toBeTruthy();
  });

  test("CASE 3: it keeps the console's rules and has its own navigation entry", async () => {
    expect(viewErrors(EVALS.spec)).toEqual([]);
    mockEvals(RUNS);
    history.replaceState(null, "", "/console/");
    render(<App />);
    const entry = await screen.findByRole("button", { name: "Evals" });
    expect((entry as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(entry);
    expect(await screen.findByRole("heading", { name: "Eval runs" })).toBeTruthy();
    await waitFor(() => expect(cells()).toHaveLength(RUNS.length));
    expect(window.location.pathname).toBe("/console/v/evals");
  });
});

// The built-in decisions views (src/sortyard/console/views/{decisions,project-decisions,
// item-decisions}.json, sy-console-view-decisions): the workspace's decisions from listDecisions at
// /decisions, narrowed at /projects/<project>/decisions and /items/<item>/decisions. The fake API
// answers with decisions-view.fixture.json, which tests/test_api_views.py holds equal to what the
// API on Postgres answers each of these reads.
describe("the built-in decisions views", () => {
  const VIEWS: ReturnType<typeof served<ViewLike>>[] = [DECISIONS, PROJECT_DECISIONS, ITEM_DECISIONS].map((v) => served({ ...v, builtin: true }));
  const ANSWERS = DECISIONS_FIXTURE as unknown as Record<string, { items: unknown[]; next_cursor: null }>;
  // listDecisions as the API answered each read; a read the fixture does not hold is a 404.
  function mockDecisions() {
    const fn = vi.fn(async (url: string, init?: RequestInit) => {
      const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
      if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
      if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", project_id: null, expires_at: "x" });
      if (url === "/v1/workspaces/ws-1/views") return Response.json({ items: VIEWS });
      const view = VIEWS.find((v) => url === `/v1/workspaces/ws-1/views/${v.id}`);
      if (view) return Response.json(view);
      if (url === "/v1/workspaces/ws-1/item-projects")
        return Response.json({ items: [{ project_id: "proj-a", counts: {} }, { project_id: "proj-c", counts: {} }] });
      const u = new URL(url, "http://x");
      if (u.pathname === "/v1/workspaces/ws-1/decisions") {
        const q = u.searchParams;
        const key = q.get("task_id")
          ? `listDecisions:item:${q.get("task_id")}`
          : q.get("project_id")
            ? `listDecisions:project:${q.get("project_id")}`
            : "listDecisions";
        if (Object.hasOwn(ANSWERS, key)) return Response.json(ANSWERS[key]);
      }
      return new Response("{}", { status: 404 });
    });
    vi.stubGlobal("fetch", fn);
    return fn;
  }
  const cells = () =>
    within(screen.getByRole("table"))
      .getAllByRole("row")
      .slice(1)
      .map((r) => Array.from(r.querySelectorAll("td")).map((c) => c.textContent));
  const hrefs = () => within(screen.getByRole("table")).queryAllByRole("link").map((a) => a.getAttribute("href"));
  const navEntry = async (name: string) =>
    (await within(await screen.findByRole("navigation", { name: "Main" })).findByRole("button", { name })) as HTMLButtonElement;
  const ROWS = {
    open: ["Which way for dec-open?", "item-x", "open", "", "", ""],
    old: ["Which way for dec-old?", "item-x", "answered", "left", "op-operator", "2026-12-15T10:00:00Z"],
    new: ["Which way for dec-new?", "item-z", "answered", "right", "op-operator", "2026-12-14T11:30:00Z"],
    mid: ["Which way for dec-mid?", "item-y", "defaulted", "left", "", "2026-12-13T00:00:00Z"],
    legacy: ["Which way for dec-legacy?", "Task task-legacy (no item)", "answered", "right", "op-operator", "2026-12-11T09:00:00Z"],
    none: ["Which way for dec-none?", "No item", "answered", "left", "op-operator", "2026-12-09T09:00:00Z"],
  };

  test("CASE 1: /decisions shows the decisions newest first, each with an item linking to it", async () => {
    const fn = mockDecisions();
    history.replaceState(null, "", "/console/decisions");
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Decisions" })).toBeTruthy();
    await waitFor(() => expect(cells()).toHaveLength(6));
    const table = within(screen.getByRole("table"));
    for (const h of ["Decision", "Item", "State", "Answer", "Decided by", "Decided"]) expect(table.getByText(h)).toBeTruthy();
    // Newest decided first, the open question (not decided yet) before them all.
    expect(cells()).toEqual([ROWS.open, ROWS.old, ROWS.new, ROWS.mid, ROWS.legacy, ROWS.none]);
    // Only a decision about an admitted item links, and to that item; the others say they have none.
    expect(hrefs()).toEqual(["#/items/item-x", "#/items/item-x", "#/items/item-z", "#/items/item-y"]);
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/decisions");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  test("CASE 1: following a row's item link opens that item", async () => {
    mockDecisions();
    history.replaceState(null, "", "/console/decisions");
    render(<App />);
    await waitFor(() => expect(cells()).toHaveLength(6));
    const link = within(screen.getByRole("table")).getAllByRole("link")[2];
    expect(link.textContent).toBe("item-z");
    fireEvent.click(link);
    expect(await screen.findByRole("heading", { name: "Item item-z" })).toBeTruthy();
    expect(window.location.hash).toBe("#/items/item-z");
  });

  test("CASE 2: picking a project narrows the navigation's entry to that project's decisions", async () => {
    const fn = mockDecisions();
    history.replaceState(null, "", "/console/");
    render(<App />);
    const entry = await navEntry("Project decisions");
    expect(entry.disabled).toBe(true);
    expect(entry.title).toBe("Pick a project to open this view");
    await screen.findByRole("option", { name: "proj-a" });
    fireEvent.change(screen.getByLabelText("Project"), { target: { value: "proj-a" } });
    await waitFor(() => expect(entry.disabled).toBe(false));
    fireEvent.click(entry);
    expect(await screen.findByRole("heading", { name: "Decisions in this project" })).toBeTruthy();
    expect(window.location.pathname).toBe("/console/v/project-decisions/proj-a");
    await waitFor(() => expect(cells()).toHaveLength(4));
    expect(cells()).toEqual([ROWS.open, ROWS.old, ROWS.new, ROWS.legacy]);
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/decisions?project_id=proj-a");
  });

  test("CASE 2: on an item's page the navigation opens that item's decisions", async () => {
    const fn = mockDecisions();
    history.replaceState(null, "", "/console/");
    render(<App />);
    const idle = await navEntry("Item decisions");
    expect(idle.disabled).toBe(true);
    expect(idle.title).toBe("Open an item to open this view");
    cleanup();
    history.replaceState(null, "", "/console/items/item-x");
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Item item-x" })).toBeTruthy();
    const entry = await navEntry("Item decisions");
    await waitFor(() => expect(entry.disabled).toBe(false));
    fireEvent.click(entry);
    expect(await screen.findByRole("heading", { name: "Decisions about this item" })).toBeTruthy();
    expect(window.location.pathname).toBe("/console/v/item-decisions/item-x");
    await waitFor(() => expect(cells()).toHaveLength(2));
    expect(cells()).toEqual([ROWS.open, ROWS.old]);
    expect(hrefs()).toEqual(["#/items/item-x", "#/items/item-x"]);
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/decisions?task_id=item-x");
    // A task that is no item: its decision shows, saying so, with no link to a missing item.
    cleanup();
    history.replaceState(null, "", "/console/items/task-legacy/decisions");
    render(<App />);
    await waitFor(() => expect(cells()).toEqual([ROWS.legacy]));
    expect(hrefs()).toEqual([]);
  });

  test("CASE 1: on an item's page Item decisions opens that item's decisions; away from an item it is unavailable", async () => {
    // As deployed: the built-in Item view takes /items/<item>, so the item page is a view.
    VIEWS.push(served({ ...ITEM, builtin: true }));
    try {
      const fn = mockDecisions();
      // Away from an item: unavailable, asking for an item, never for a project.
      history.replaceState(null, "", "/console/decisions");
      render(<App />);
      await waitFor(() => expect(cells()).toHaveLength(6));
      const away = await navEntry("Item decisions");
      expect(away.disabled).toBe(true);
      expect(away.title).toBe("Open an item to open this view");
      expect(away.title).not.toMatch(/project/i);
      // From the list, follow an item link: the item's page, where the entry is enabled.
      fireEvent.click(within(screen.getByRole("table")).getAllByRole("link")[0]);
      await waitFor(() => expect(window.location.hash).toBe("#/items/item-x"));
      const entry = await navEntry("Item decisions");
      await waitFor(() => expect(entry.disabled).toBe(false));
      // One click: that item's decisions, narrowed to it.
      fireEvent.click(entry);
      expect(await screen.findByRole("heading", { name: "Decisions about this item" })).toBeTruthy();
      expect(window.location.pathname).toBe("/console/v/item-decisions/item-x");
      await waitFor(() => expect(cells()).toEqual([ROWS.open, ROWS.old]));
      expect(urls(fn)).toContain("/v1/workspaces/ws-1/decisions?task_id=item-x");
      // There, at the view's canonical path, the item is still the one open: its entries stay enabled.
      const here = await navEntry("Item decisions");
      expect(here.disabled).toBe(false);
      expect(here.getAttribute("aria-current")).toBe("page");
      const item = await navEntry("Item");
      expect(item.disabled).toBe(false);
      fireEvent.click(item);
      expect(window.location.pathname).toBe("/console/v/item/item-x");
      // On the Item view opened from the navigation, Item decisions still opens this item's decisions.
      const back = await navEntry("Item decisions");
      await waitFor(() => expect(back.disabled).toBe(false));
      fireEvent.click(back);
      expect(window.location.pathname).toBe("/console/v/item-decisions/item-x");
      await waitFor(() => expect(cells()).toEqual([ROWS.open, ROWS.old]));
    } finally {
      VIEWS.pop();
    }
  });

  test("CASE 2: a project with no decisions shows the empty state, not an error", async () => {
    mockDecisions();
    history.replaceState(null, "", "/console/projects/proj-c/decisions");
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Decisions in this project" })).toBeTruthy();
    expect(await screen.findByText("No decisions in this project")).toBeTruthy();
    expect(cells()).toEqual([["No decisions in this project"]]);
    expect(hrefs()).toEqual([]);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
