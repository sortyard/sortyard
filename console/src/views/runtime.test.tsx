// The view runtime (owner intent I96): a view's bindings are read with the session token and the
// route parameters, fill the data model, refresh, and a failed one shows in place; a view naming a
// component outside the catalog is refused before anything renders or is read.
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { App } from "../App";
// @ts-expect-error: a plain .mjs script with no type declarations
import { render as renderOperations } from "../../scripts/operations.mjs";
import { CATALOG_ID } from "../catalog/registry";
import openapi from "../../../spec/openapi.json";
import operations from "./get-operations.json";
import { bindingUrl, consoleSegments, refreshMs, viewErrors, viewTarget } from "./runtime";
import { ViewPage } from "./ViewPage";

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
  });

  test("binding URLs, the workspace never a parameter, and the refresh minimum", () => {
    expect(bindingUrl({ path: "/v", operation: "getView", params: { view_id: "a/b" } }, "w s", {})).toBe("/v1/workspaces/w%20s/views/a%2Fb");
    expect(() => bindingUrl({ path: "/v", operation: "listViews", params: { workspace_id: "x" } }, "w", {})).toThrow(/workspace/);
    expect(() => bindingUrl({ path: "/v", operation: "toString" }, "w", {})).toThrow(/not an operation/);
    expect(refreshMs({ path: "/", operation: "x", refresh_seconds: 0 })).toBe(5000);
    expect(refreshMs({ path: "/", operation: "x", refresh_seconds: 60 })).toBe(60000);
    expect(refreshMs({ path: "/", operation: "x" })).toBeNull();
  });

  test("get-operations.json is spec/openapi.json's GET operations (node scripts/operations.mjs)", () => {
    expect(JSON.stringify(operations, null, 1) + "\n").toBe(renderOperations(openapi));
  });
});
