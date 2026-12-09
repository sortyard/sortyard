// The view runtime (owner intent I96): a view's bindings are read with the session token and the
// route parameters, fill the data model, refresh, and a failed one shows in place; a view naming a
// component outside the catalog is refused before anything renders or is read.
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../App";
import { CATALOG_ID } from "../catalog/registry";
import openapi from "../../../spec/openapi.json";
import operations from "./get-operations.json";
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

type Handler = (url: string) => Response | undefined;
function mockApi(view: unknown, handler: Handler = () => undefined) {
  let n = 0;
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    const own = handler(url);
    if (own) return own;
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", project_id: null, expires_at: "x" });
    if (url === "/v1/workspaces/ws-1/views") return Response.json({ items: [view] });
    if (url === "/v1/workspaces/ws-1/views/project") return Response.json(view);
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

// The built-in throughput view (sy-console-view-throughput, owner intent I96), as shipped in
// src/sortyard/console/views/throughput.json beside board.json, opened at its own route.
describe("the throughput view", () => {
  const THROUGHPUT = { ...throughputView, builtin: true };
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
  const answer = (n: number, fill: (i: number) => Record<string, unknown>, oldest: Record<string, unknown>) => ({
    project_id: "proj-tp",
    days: n,
    window_start: "2026-12-01T00:00:00+00:00",
    computed_at: "2026-12-14T12:00:00+00:00",
    daily: days(n, fill),
    hours_by_state: {},
    oldest_open: oldest,
  });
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
      const oldest = { work: { item_id: "tp-open", state: "building", entered_at: "2026-12-10T00:00:00+00:00", age_seconds: 388800 } };
      // The last day of each window is today: three merges today, a median of 2.5 h.
      return Response.json(
        answer(n, (i) => (i === n - 1 ? { merged: 3, merge_hours_median: 2.5 } : i === 0 ? { merged: 1, merge_hours_median: 4 } : {}), oldest),
      );
    });
    history.replaceState(null, "", "/console/throughput/proj-tp");
    const { container } = render(<App />);
    return { fn, container };
  }
  const stat = (label: string) => screen.getByText(label).parentElement as HTMLElement;

  test("opening /throughput/{project_id} renders the tiles and both charts from the seeded reads", async () => {
    const { fn, container } = open(true);
    expect(await screen.findByText("Throughput", { selector: "h1, h2, h3, h4" })).toBeTruthy();
    await waitFor(() => expect(stat("Merged today (UTC)").textContent).toContain("3"));
    expect(stat("Median hours to merge today (UTC)").textContent).toContain("2.5");
    expect(stat("Oldest open item in work").textContent).toContain("tp-open");
    expect(stat("Oldest open item in work").textContent).toContain("2026-12-10T00:00:00+00:00");
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/item-throughput?project_id=proj-tp&days=14");
    expect(urls(fn)).toContain("/v1/workspaces/ws-1/item-throughput?project_id=proj-tp&days=1");
    await waitFor(() => expect(container.querySelector(".recharts-bar")).not.toBeNull());
    await waitFor(() => expect(container.querySelector(".recharts-line")).not.toBeNull());
    expect(screen.getByText("Merged")).toBeTruthy();
    expect(screen.getByText("Median hours from admission to merge")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.textContent).not.toContain("No data");
  });

  test("with no data it renders the empty state, not an error", async () => {
    const { container } = open(false);
    await waitFor(() => expect(stat("Merged today (UTC)").textContent).toContain("0"));
    // No merge in the window: the median line has nothing to plot and says so.
    await waitFor(() => expect(container.textContent).toContain("No data"));
    expect(stat("Oldest open item in work").textContent).toBe("Oldest open item in work");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(container.querySelector(".recharts-line")).toBeNull();
  });
});
