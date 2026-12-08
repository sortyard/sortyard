import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { resetProviders } from "./provider-store";

// A contract-level fake of the definition registry's operations (spec/openapi.json:
// getEffectiveDefinition, listDefinitionVersions, getDefinitionVersion, checkDefinition,
// adoptDefinitionVersion), holding the versions in memory. Its check is a stand-in for the
// API's rules: a state whose `next` is empty has no exit.
const WS = "/v1/workspaces/ws-1/definitions";
const DEFAULT_TABLE = '[states.building]\nowner = "executor"\nlimit = { by = "risk-tier", low = "30m", medium = "1h", high = "2h" }\nnext = { built = "checking" }\n';
const DEFAULT_POLICY = "version = 1\n";

interface Version {
  kind: string;
  scope: "project" | "workspace";
  project_id: string | null;
  version: number;
  text: string;
  adopted_by: { kind: string; id: string };
  adopted_at: string;
  reason: string | null;
  follow?: "default" | null;
}
let stored: Version[] = [];

function defaults(kind: string) {
  return {
    kind,
    scope: "default",
    project_id: null,
    version: null,
    text: kind === "state-table" ? DEFAULT_TABLE : DEFAULT_POLICY,
    adopted_by: null,
    adopted_at: null,
    reason: null,
  };
}

function check(text: string): string[] {
  return /next = \{\s*\}/.test(text) ? ["state 'building': has no exit: next is empty"] : [];
}

function fakeApi(role: string) {
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    const method = init?.method ?? "GET";
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role, project_id: null, expires_at: "x" });
    if (url.endsWith("/item-projects")) return Response.json({ items: [{ project_id: "proj-a", counts: {} }] });
    const u = new URL(url, "http://console.test");
    const m = u.pathname.match(/^\/v1\/workspaces\/ws-1\/definitions\/([a-z-]+)(\/versions|\/check)?(?:\/(\d+))?$/);
    if (!m) return new Response("{}", { status: 404 });
    const [, kind, tail, number] = m;
    const project = u.searchParams.get("project_id");
    const mine = (p: string | null) =>
      stored.filter((v) => v.kind === kind && v.project_id === p).sort((a, b) => b.version - a.version);
    if (!tail && method === "GET") {
      const found = (project ? mine(project)[0] : undefined) ?? mine(null)[0];
      if (found?.follow === "default") return Response.json({ ...defaults(kind), followed_by: found });
      return Response.json(found ?? defaults(kind));
    }
    if (tail === "/versions" && method === "GET" && number)
      return Response.json(mine(project).find((v) => v.version === Number(number)));
    if (tail === "/versions" && method === "GET") return Response.json({ items: mine(project) });
    const body = JSON.parse(String(init?.body));
    if (tail === "/check") return Response.json({ ok: check(body.text).length === 0, errors: check(body.text) });
    if (tail === "/versions" && method === "POST") {
      if (role === "viewer") return Response.json({ title: "Forbidden", status: 403, detail: "no" }, { status: 403 });
      const errors = body.follow === "default" ? [] : check(body.text);
      if (errors.length)
        return Response.json(
          { title: "Unprocessable", status: 422, detail: errors.join("; "), reason_code: "definition", errors },
          { status: 422 },
        );
      const scope = body.project_id ?? null;
      const v: Version = {
        kind,
        scope: scope ? "project" : "workspace",
        project_id: scope,
        version: (mine(scope)[0]?.version ?? 0) + 1,
        text: body.follow === "default" ? "" : body.text,
        follow: body.follow ?? null,
        adopted_by: { kind: "operator", id: "op-operator" },
        adopted_at: "2026-12-06T12:00:00Z",
        reason: body.reason ?? null,
      };
      stored.push(v);
      return Response.json(v, { status: 201 });
    }
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
  stored = [];
  resetProviders();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function openWorkflows() {
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  fireEvent.click(await screen.findByRole("button", { name: "Workflows" }));
  return screen.findByRole("region", { name: "State table" });
}

const editor = () => screen.getByLabelText("State table text") as HTMLTextAreaElement;

test("a project with nothing adopted shows the default and says so", async () => {
  fakeApi("operator");
  await openWorkflows();
  fireEvent.change(screen.getByLabelText("For"), { target: { value: "proj-a" } });
  await waitFor(() => expect(screen.getByTestId("definition-source").textContent).toContain("project or the workspace"));
  expect(screen.getByTestId("definition-source").textContent).toContain("default Sortyard ships");
  expect(editor().value).toBe(DEFAULT_TABLE);
  expect(screen.getByText("None adopted here yet.")).toBeTruthy();
});

test("an operator changes building's limit for one project, checks, saves, and sees the version and its author", async () => {
  const fn = fakeApi("operator");
  await openWorkflows();
  fireEvent.change(screen.getByLabelText("For"), { target: { value: "proj-a" } });
  await waitFor(() => expect(editor().value).toBe(DEFAULT_TABLE));
  fireEvent.change(editor(), { target: { value: DEFAULT_TABLE.replace('medium = "1h"', 'medium = "3h"') } });
  fireEvent.click(screen.getByRole("button", { name: "Check" }));
  expect((await screen.findByText(/The check passes/)).textContent).toContain("every rule holds");
  fireEvent.change(screen.getByLabelText("Why (kept with the version)"), { target: { value: "builds are slow here" } });
  fireEvent.click(screen.getByRole("button", { name: "Save for project proj-a" }));
  const saved = await screen.findByText(/Saved as version 1/);
  expect(saved.textContent).toContain("operator op-operator");
  await waitFor(() => expect(screen.getByTestId("definition-source").textContent).toContain("Version 1 of project proj-a"));
  expect(screen.getByTestId("definition-source").textContent).toContain("operator op-operator");
  const versions = within(screen.getByRole("list", { name: "Versions" }));
  expect(versions.getByText("Version 1")).toBeTruthy();
  expect(versions.getByText("builds are slow here")).toBeTruthy();
  const post = fn.mock.calls.find(([url, init]) => init?.method === "POST" && String(url).endsWith("/versions"));
  expect(post?.[0]).toBe(`${WS}/state-table/versions`);
  expect(JSON.parse(String(post?.[1]?.body))).toEqual({
    text: DEFAULT_TABLE.replace('medium = "1h"', 'medium = "3h"'),
    project_id: "proj-a",
    reason: "builds are slow here",
  });
});

test("a table with a state that has no exit shows the validator's message and is not saved", async () => {
  const fn = fakeApi("operator");
  await openWorkflows();
  await waitFor(() => expect(editor().value).toBe(DEFAULT_TABLE));
  fireEvent.change(editor(), { target: { value: DEFAULT_TABLE.replace('next = { built = "checking" }', "next = {}") } });
  fireEvent.click(screen.getByRole("button", { name: "Save for the workspace" }));
  const refusal = await screen.findByText(/has no exit: next is empty/);
  expect(refusal.closest("[role=alert]")?.textContent).toContain("it cannot be saved");
  expect(fn.mock.calls.some(([url, init]) => init?.method === "POST" && String(url).endsWith("/versions"))).toBe(false);
  expect(stored).toEqual([]);
});

test("a viewer reads the definitions and has nothing to save", async () => {
  fakeApi("viewer");
  await openWorkflows();
  await waitFor(() => expect(editor().value).toBe(DEFAULT_TABLE));
  expect(editor().readOnly).toBe(true);
  expect(screen.queryByRole("button", { name: /^Save/ })).toBeNull();
  expect(screen.getByText(/Only an admin or an operator can change them/)).toBeTruthy();
});

test("a project with no items is opened by its id, and adopts the workspace's table unchanged", async () => {
  fakeApi("operator");
  await openWorkflows();
  await waitFor(() => expect(editor().value).toBe(DEFAULT_TABLE));
  // The workspace adopts a table of its own first.
  fireEvent.change(editor(), { target: { value: DEFAULT_TABLE.replace('low = "30m"', 'low = "45m"') } });
  fireEvent.click(screen.getByRole("button", { name: "Save for the workspace" }));
  await screen.findByText(/Saved as version 1/);
  fireEvent.change(screen.getByLabelText("Another project (its id)"), { target: { value: "proj-new" } });
  fireEvent.click(screen.getByRole("button", { name: "Open project" }));
  await waitFor(() => expect(screen.getByTestId("definition-source").textContent).toContain("of the workspace"));
  const save = screen.getByRole("button", { name: "Save for project proj-new" }) as HTMLButtonElement;
  expect(save.disabled).toBe(false); // inherited: saving makes it the project's own
  fireEvent.click(save);
  await screen.findByText(/Saved as version 1/);
  expect(stored.map((v) => [v.project_id, v.version])).toEqual([
    [null, 1],
    ["proj-new", 1],
  ]);
});

test("a project that holds a copy follows the default again, and its versions say so", async () => {
  const fn = fakeApi("operator");
  stored.push({
    kind: "state-table",
    scope: "project",
    project_id: "proj-a",
    version: 1,
    text: DEFAULT_TABLE.replace('medium = "1h"', 'medium = "3h"'),
    adopted_by: { kind: "operator", id: "op-operator" },
    adopted_at: "2026-12-01T12:00:00Z",
    reason: null,
    follow: null,
  });
  await openWorkflows();
  fireEvent.change(screen.getByLabelText("For"), { target: { value: "proj-a" } });
  await waitFor(() => expect(screen.getByTestId("definition-source").textContent).toContain("Version 1 of project proj-a"));
  fireEvent.change(screen.getByLabelText("Why (kept with the version)"), { target: { value: "track the release" } });
  fireEvent.click(screen.getByRole("button", { name: "Follow the default for project proj-a" }));
  expect((await screen.findByText(/Saved as version 2/)).textContent).toContain("follows the default");
  await waitFor(() => expect(editor().value).toBe(DEFAULT_TABLE));
  const source = screen.getByTestId("definition-source").textContent;
  expect(source).toContain("Version 2 of project proj-a follows the default Sortyard ships");
  expect(source).toContain("operator op-operator");
  const versions = within(screen.getByRole("list", { name: "Versions" }));
  expect(versions.getByText("Follows the default")).toBeTruthy();
  expect(versions.getByText("track the release")).toBeTruthy();
  expect(versions.queryByRole("button", { name: "Open version 2" })).toBeNull();
  expect(screen.queryByRole("button", { name: /^Follow the default/ })).toBeNull();
  const post = fn.mock.calls.find(([url, init]) => init?.method === "POST" && String(url).endsWith("/versions"));
  expect(JSON.parse(String(post?.[1]?.body))).toEqual({ follow: "default", project_id: "proj-a", reason: "track the release" });
});

test("the editor stays read-only until the default it is to show has been read, and no edit is lost", async () => {
  const inner = fakeApi("operator");
  let release: () => void = () => undefined;
  let held = false;
  const hold = new Promise<void>((r) => (release = r));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      const answer = await inner(url, init);
      if (init?.method === "POST" && String(url).endsWith("/versions")) held = true;
      else if (held && (init?.method ?? "GET") === "GET") await hold;
      return answer;
    }),
  );
  stored.push({
    kind: "state-table",
    scope: "workspace",
    project_id: null,
    version: 1,
    text: DEFAULT_TABLE.replace('medium = "1h"', 'medium = "3h"'),
    adopted_by: { kind: "operator", id: "op-operator" },
    adopted_at: "2026-12-01T12:00:00Z",
    reason: null,
    follow: null,
  });
  await openWorkflows();
  await waitFor(() => expect(editor().value).toContain('medium = "3h"'));
  fireEvent.click(screen.getByRole("button", { name: "Follow the default for the workspace" }));
  await screen.findByText(/Saved as version 2/);
  // The refresh is still pending: the editor takes no edit that it would overwrite.
  expect(editor().readOnly).toBe(true);
  release();
  await waitFor(() => expect(editor().value).toBe(DEFAULT_TABLE));
  expect(editor().readOnly).toBe(false);
  fireEvent.change(editor(), { target: { value: DEFAULT_TABLE + "# mine\n" } });
  expect(editor().value).toBe(DEFAULT_TABLE + "# mine\n");
});
