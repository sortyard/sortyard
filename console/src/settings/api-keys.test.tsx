import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { resetCredentials } from "./credential-store";
import { resetProviders } from "./provider-store";

// A contract-level fake of the calls this screen makes (GET /v1/session, and listCredentials,
// setCredential and removeCredential as spec/openapi.json describes them), holding the
// credentials' metadata in memory. Like the API it never answers a value.
const BASE = "/v1/workspaces/ws-1/credentials";
const ACTOR = { kind: "operator", id: "op-admin" };
const KEYS: Record<string, string> = {
  "byos/claude": ".credentials.json",
  "byos/codex": "auth.json",
  "byok/anthropic": "ANTHROPIC_API_KEY",
  "byok/openai": "OPENAI_API_KEY",
};
const SECRET = "sk-ant-THE-VALUE-never-rendered";
const ROTATED = "sk-ant-ROTATED-never-rendered";

let held: Record<string, string[]> = {};
let sent: string[] = [];

function listing() {
  return {
    kinds: Object.entries(KEYS).map(([kind, key]) => ({
      kind,
      keys: [key],
      credentials: (held[kind] ?? []).sort().map((name) => ({
        kind,
        name,
        set: true,
        keys: [key],
        updated_at: "2026-12-03T12:00:00Z",
        updated_by: ACTOR,
        status: null,
      })),
    })),
  };
}

function fakeApi(role: string, projectId: string | null = null) {
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    const method = init?.method ?? "GET";
    if (url === "/v1/session")
      return Response.json({ workspace_id: "ws-1", role, project_id: projectId, expires_at: "x" });
    if (url.endsWith("/item-projects")) return Response.json({ items: [] });
    if (url.endsWith("/provider-config")) return Response.json({ items: [] });
    if (url === BASE && method === "GET") return Response.json(listing());
    const m = url.match(/^\/v1\/workspaces\/ws-1\/credentials\/(\w+)\/(\w+)\/([a-z0-9-]+)$/);
    if (m && (method === "PUT" || method === "DELETE")) {
      if (role !== "admin" || projectId !== null)
        return Response.json({ type: "about:blank", title: "Forbidden", status: 403, detail: "admin only" }, { status: 403 });
      const kind = `${m[1]}/${m[2]}`;
      const names = held[kind] ?? [];
      if (method === "DELETE") {
        if (!names.includes(m[3])) return Response.json({ title: "Not Found", status: 404 }, { status: 404 });
        held[kind] = names.filter((n) => n !== m[3]);
        return new Response(null, { status: 204 });
      }
      const body = JSON.parse(String(init?.body));
      expect(Object.keys(body)).toEqual(["files"]);
      expect(Object.keys(body.files)).toEqual([KEYS[kind]]);
      sent.push(body.files[KEYS[kind]]);
      const existed = names.includes(m[3]);
      if (!existed) held[kind] = [...names, m[3]];
      const entry = listing().kinds.find((k) => k.kind === kind)!.credentials.find((c) => c.name === m[3]);
      return Response.json(entry, { status: existed ? 200 : 201 });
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
  held = {};
  sent = [];
  resetProviders();
  resetCredentials();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function openKeys(): Promise<HTMLElement> {
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  fireEvent.click(await screen.findByRole("button", { name: "API keys" }));
  return screen.findByRole("region", { name: "Anthropic" });
}

const keyField = (r: ReturnType<typeof within>, label: string | RegExp) => r.getByLabelText(label) as HTMLInputElement;

test("an admin adds and rotates a key: the field clears, is never pre-filled, and no key is rendered", async () => {
  fakeApi("admin");
  const card = await openKeys();
  const c = within(card);
  expect(c.getByText("Not set")).toBeTruthy();
  const field = keyField(c, "Anthropic API key");
  expect(field.type).toBe("password");
  expect(field.value).toBe("");
  expect((c.getByLabelText("Name") as HTMLInputElement).value).toBe("default");
  fireEvent.change(field, { target: { value: SECRET } });
  fireEvent.click(c.getByRole("button", { name: "Add Anthropic key" }));
  expect(field.value).toBe(""); // cleared at once, before the answer
  expect((await c.findByRole("status")).textContent).toContain("Saved default.");
  await c.findByText("1 key");
  const row = c.getByRole("listitem", { name: "default" });
  expect(within(row).getByText(/Updated by operator op-admin/)).toBeTruthy();
  expect(sent).toEqual([SECRET]);

  // Rotate: a fresh, empty password field; the new value goes once and the field clears.
  fireEvent.click(within(row).getByRole("button", { name: "Rotate default" }));
  const rotate = keyField(within(row), "New key for default");
  expect(rotate.type).toBe("password");
  expect(rotate.value).toBe("");
  fireEvent.change(rotate, { target: { value: ROTATED } });
  fireEvent.click(within(row).getByRole("button", { name: "Save new key" }));
  await waitFor(() => expect(sent).toEqual([SECRET, ROTATED]));
  await waitFor(() => expect(within(row).queryByLabelText("New key for default")).toBeNull());
  // A second named key of the same provider.
  fireEvent.change(c.getByLabelText("Name"), { target: { value: "spare" } });
  fireEvent.change(keyField(c, "Anthropic API key"), { target: { value: "sk-spare" } });
  fireEvent.click(c.getByRole("button", { name: "Add Anthropic key" }));
  await c.findByText("2 keys");
  // No key is anywhere in the page, and no field holds one.
  // The page's text and every attribute of every element (no raw-HTML read: SY-DEC-023).
  const attributes = Array.from(document.body.querySelectorAll("*")).flatMap((el) =>
    Array.from(el.attributes).map((a) => a.value),
  );
  const page = [document.body.textContent ?? "", ...attributes].join("\n");
  for (const value of [SECRET, ROTATED, "sk-spare"]) expect(page).not.toContain(value);
  for (const input of Array.from(document.querySelectorAll("input"))) expect(input.value).not.toMatch(/^sk-/);
  // An existing name is not added again: rotate it instead.
  fireEvent.change(c.getByLabelText("Name"), { target: { value: "spare" } });
  expect(c.getByText(/spare is set already/)).toBeTruthy();
  expect((c.getByRole("button", { name: "Add Anthropic key" }) as HTMLButtonElement).disabled).toBe(true);
  // The same name typed with a capital is the same name: its slug is what collides.
  fireEvent.change(c.getByLabelText("Name"), { target: { value: "Spare" } });
  expect(c.getByText(/spare is set already/)).toBeTruthy();
  expect(c.getByText("Will be stored as: spare")).toBeTruthy();
  expect((c.getByRole("button", { name: "Add Anthropic key" }) as HTMLButtonElement).disabled).toBe(true);
});

test("remove asks first, and only a confirmed remove is sent", async () => {
  held = { "byok/anthropic": ["default", "spare"] };
  const fn = fakeApi("admin");
  const c = within(await openKeys());
  const row = await c.findByRole("listitem", { name: "spare" });
  fireEvent.click(within(row).getByRole("button", { name: "Remove spare" }));
  const ask = within(row).getByRole("alertdialog");
  expect(ask.textContent).toContain("Remove the key spare?");
  fireEvent.click(within(ask).getByRole("button", { name: "Keep it" }));
  expect(fn.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
  fireEvent.click(within(row).getByRole("button", { name: "Remove spare" }));
  fireEvent.click(within(row).getByRole("button", { name: "Yes, remove spare" }));
  expect((await c.findByRole("status")).textContent).toContain("Removed spare.");
  await waitFor(() => expect(c.queryByRole("listitem", { name: "spare" })).toBeNull());
  expect(c.getByRole("listitem", { name: "default" })).toBeTruthy();
  const del = fn.mock.calls.filter(([, init]) => init?.method === "DELETE");
  expect(del.map(([url]) => url)).toEqual([`${BASE}/byok/anthropic/spare`]);
});

test("a viewer or operator sees set and not set without any action", async () => {
  held = { "byok/openai": ["default"] };
  for (const role of ["viewer", "operator"]) {
    fakeApi(role);
    const anthropic = within(await openKeys());
    expect(anthropic.getByText("Not set")).toBeTruthy();
    const openai = within(screen.getByRole("region", { name: "OpenAI" }));
    expect(openai.getByText("1 key")).toBeTruthy();
    expect(openai.getByRole("listitem", { name: "default" })).toBeTruthy();
    expect(screen.queryAllByRole("button", { name: /Add|Rotate|Remove/ })).toEqual([]);
    expect(document.querySelectorAll("input[type=password]").length).toBe(0);
    expect(screen.getByText(/Only a workspace admin can change them/)).toBeTruthy();
    cleanup();
    resetCredentials();
    resetProviders();
  }
});

test("a workspace without the installation's credentials shows the API's reason", async () => {
  const fn = vi.fn(async (url: string) => {
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "admin", project_id: null, expires_at: "x" });
    if (url.endsWith("/item-projects") || url.endsWith("/provider-config")) return Response.json({ items: [] });
    return Response.json(
      { title: "Service Unavailable", status: 503, detail: "no workspace is configured for this installation's credentials" },
      { status: 503 },
    );
  });
  vi.stubGlobal("fetch", fn);
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  fireEvent.click(await screen.findByRole("button", { name: "API keys" }));
  expect(await screen.findByText(/no workspace is configured/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
});

test("a read begun before an add cannot hide the added key, so adding it again is refused", async () => {
  const fn = fakeApi("admin");
  const real = fn.getMockImplementation()!;
  const c = within(await openKeys());
  // The next list read is held, and answers with the list as it was before the add.
  let release: () => void = () => {};
  const before = listing();
  fn.mockImplementationOnce(
    (url: string) =>
      new Promise<Response>((resolve) => {
        release = () => resolve(Response.json(before));
        void url;
      }),
  );
  const { loadCredentials } = await import("./credential-store");
  const stale = loadCredentials("ws-1");
  fn.mockImplementation(real);
  fireEvent.change(keyField(c, "Anthropic API key"), { target: { value: SECRET } });
  fireEvent.click(c.getByRole("button", { name: "Add Anthropic key" }));
  await c.findByText("1 key");
  release();
  await stale;
  expect(c.getByRole("listitem", { name: "default" })).toBeTruthy();
  fireEvent.change(c.getByLabelText("Name"), { target: { value: "default" } });
  expect(c.getByText(/default is set already/)).toBeTruthy();
});

test("a second add of a name still being saved keeps what was typed and sends nothing", async () => {
  const fn = fakeApi("admin");
  const real = fn.getMockImplementation()!;
  let release: () => void = () => {};
  fn.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === "PUT")
      return new Promise<Response>((resolve) => {
        release = () => void real(url, init).then(resolve);
      });
    return real(url, init);
  });
  const c = within(await openKeys());
  fireEvent.change(keyField(c, "Anthropic API key"), { target: { value: SECRET } });
  fireEvent.click(c.getByRole("button", { name: "Add Anthropic key" }));
  await waitFor(() => expect(fn.mock.calls.some(([, init]) => init?.method === "PUT")).toBe(true));
  fireEvent.change(c.getByLabelText("Name"), { target: { value: "default" } });
  expect(c.getByText("default is being saved.")).toBeTruthy();
  fireEvent.change(keyField(c, "Anthropic API key"), { target: { value: "sk-second" } });
  const add = c.getByRole("button", { name: "Add Anthropic key" }) as HTMLButtonElement;
  expect(add.disabled).toBe(true);
  fireEvent.submit(add.closest("form")!);
  expect(keyField(c, "Anthropic API key").value).toBe("sk-second"); // kept, not sent
  expect(fn.mock.calls.filter(([, init]) => init?.method === "PUT").length).toBe(1);
  release();
  await c.findByText("1 key");
});

test("a write refused for want of a credential workspace shows the API's reason", async () => {
  const fn = fakeApi("admin");
  const real = fn.getMockImplementation()!;
  const c = within(await openKeys());
  fn.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === "PUT")
      return Response.json(
        { title: "Service Unavailable", status: 503, detail: "no workspace is configured", reason_code: "credential_workspace" },
        { status: 503 },
      );
    return real(url, init);
  });
  fireEvent.change(keyField(c, "Anthropic API key"), { target: { value: SECRET } });
  fireEvent.click(c.getByRole("button", { name: "Add Anthropic key" }));
  expect((await c.findByRole("alert")).textContent).toContain("Not saved: no workspace is configured.");
});

test("a lost answer whose list cannot be read again says the list may be out of date", async () => {
  const fn = fakeApi("admin");
  const c = within(await openKeys());
  fn.mockImplementation(async () => {
    throw new TypeError("network error");
  });
  fireEvent.change(keyField(c, "Anthropic API key"), { target: { value: SECRET } });
  fireEvent.click(c.getByRole("button", { name: "Add Anthropic key" }));
  const said = await screen.findByText(/could not be read again: it may be out of date/);
  expect(said.textContent).not.toContain("shows what Sortyard holds now");
});

test("the remove confirmation takes focus and gives it back when kept", async () => {
  held = { "byok/anthropic": ["default"] };
  fakeApi("admin");
  const c = within(await openKeys());
  const row = await c.findByRole("listitem", { name: "default" });
  const remove = within(row).getByRole("button", { name: "Remove default" });
  remove.focus();
  fireEvent.click(remove);
  const keep = within(row).getByRole("button", { name: "Keep it" });
  await waitFor(() => expect(document.activeElement).toBe(keep));
  fireEvent.keyDown(keep, { key: "Escape" });
  await waitFor(() =>
    expect(document.activeElement).toBe(within(row).getByRole("button", { name: "Remove default" })),
  );
});

test("a key out of quota says so, with when it is back, and one with quota says nothing", async () => {
  held = { "byok/anthropic": ["default", "spare"] };
  const until = new Date(Date.now() + 2 * 3600_000);
  const fn = fakeApi("viewer");
  const real = fn.getMockImplementation()!;
  fn.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url === BASE) {
      const body = listing();
      for (const k of body.kinds)
        for (const c of k.credentials as Array<Record<string, unknown>>)
          c.capacity =
            c.name === "default" ? { state: "exhausted", until: until.toISOString() } : { state: "ok", until: null };
      return Response.json(body);
    }
    return real(url, init);
  });
  const c = within(await openKeys());
  const row = await c.findByRole("listitem", { name: "default" });
  const time = until.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  expect(within(row).getByText(new RegExp(`out of quota until .*${time.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`))).toBeTruthy();
  const spare = c.getByRole("listitem", { name: "spare" });
  expect(within(spare).queryByText(/out of quota/)).toBeNull();
});

// ---- Settings › Access (sy-console-access-v2), CASES 1-4 through App. ----
// A contract-level fake of listMembers, changeMemberRole, removeMember, listRoleBindings,
// listRoleBindingTokens, revokeToken, issueOperatorToken and issueServiceAccountToken as
// spec/openapi.json and the API enforce them: member writes only from a person's own signed-in
// session (members.py, 403 session_required for a bearer token), the token list to any person
// role, issue and revoke an admin's, a service-account token confined as
// auth.issue_service_account_token requires (422 otherwise), bindings paged by cursor. It holds
// every token's value, which only an issue's answer carries, each issue its own, so the test can
// check no value reaches the page except the newest in the shown-once dialog.
const WS = "/v1/workspaces/ws-1";
const HELD_VALUE = "sy_op_HELD-token-value-never-listed";
const ME = "pr-admin";
type Tok = { id: string; kind: string; role: string; issued_at: string; expires_at: string; break_glass: boolean; on_behalf_of: { kind: string; id: string } | null; project_id: string | null; stage_run_id: string | null; value: string; revoked: boolean };
type Binding = { id: string; workspace_id: string; principal: { kind: string; id: string }; role: string; scope: { kind: string; ref?: string } };
let members: { workspace_id: string; principal_id: string; role: string; project_scope: string | null }[];
let bindings: Binding[];
let tokens: Record<string, Tok[]>;
let issued: string[];
let calls: string[];
// The principal whose session the cookie holds (ME unless a test signs another person in).
let cookie: string;
// While set, list answers are held here (each with the snapshot taken when it was asked), so a
// test can answer them out of order.
let gate: { members: (() => void)[]; tokens: (() => void)[] } | null;

const binding = (id: string, kind: string, principal: string, role: string, scope: Binding["scope"] = { kind: "workspace" }): Binding => ({
  id,
  workspace_id: "ws-1",
  principal: { kind, id: principal },
  role,
  scope,
});
const tok = (id: string, value: string, behalf: string): Tok => ({
  id,
  kind: "operator",
  role: "admin",
  issued_at: "2026-12-17T08:00:00Z",
  expires_at: "2026-12-17T20:00:00Z",
  break_glass: true,
  on_behalf_of: { kind: "human", id: behalf },
  project_id: null,
  stage_run_id: null,
  value,
  revoked: false,
});

function seedAccess() {
  members = [
    { workspace_id: "ws-1", principal_id: "pr-alice", role: "owner", project_scope: null },
    { workspace_id: "ws-1", principal_id: "pr-bob", role: "member", project_scope: null },
    { workspace_id: "ws-1", principal_id: "pr-carol", role: "viewer", project_scope: "proj-a" },
    { workspace_id: "ws-1", principal_id: ME, role: "admin", project_scope: null },
  ];
  bindings = [
    binding("rb-admin", "operator", "op-admin", "admin"),
    binding("rb-agent", "agent", "sa-conductor", "agent-service-account"),
  ];
  tokens = { "rb-admin": [tok("tok-1", HELD_VALUE, "Alice")], "rb-agent": [] };
  issued = [];
  calls = [];
  gate = null;
  cookie = ME;
}

const listed = (t: Tok) => {
  const { value: _v, revoked: _r, ...rest } = t;
  return rest;
};
/** A refusal as the API sends it (ApiError.problem, routing.PROBLEM): an RFC 9457 Problem of
 * spec/openapi.json (type, title and status required), as application/problem+json. */
const TITLES: Record<number, string> = { 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 409: "Conflict", 422: "Unprocessable Content" };
const problem = (status: number, detail: string, reason: string) =>
  new Response(JSON.stringify({ type: "about:blank", title: TITLES[status], status, detail, reason_code: reason }), {
    status,
    headers: { "Content-Type": "application/problem+json" },
  });
/** The stage runs the fake knows, and the project each is in (auth._stage_run_project). */
const STAGE_RUNS: Record<string, string> = { "sr-1": "proj-a" };

/** The service-account issue rules of auth.issue_service_account_token. */
function serviceAccountRefusal(b: Binding, body: { agent_role: string; project_id?: string; stage_run_id?: string }) {
  let project = body.project_id ?? null;
  if (b.scope.kind === "project") {
    if (project && project !== b.scope.ref) return problem(422, "the binding is scoped to another project", "out_of_binding_scope");
    project = b.scope.ref ?? null;
  }
  const role = body.agent_role;
  if (role === "build-worker") {
    if (!body.stage_run_id) return problem(422, "a build-worker token is confined to one stage run: stage_run_id is required", "invalid");
    if (project) return problem(422, "a build-worker token is confined by stage_run_id only", "invalid");
    if (!(body.stage_run_id in STAGE_RUNS)) return problem(404, "no such stage run", "not_found");
  } else if (body.stage_run_id) return problem(422, "stage_run_id confines build-worker tokens only", "invalid");
  if (role === "sensor" && !project) return problem(422, "a sensor token is confined to its project: project_id is required", "invalid");
  if ((role === "conductor" || role === "notifier") && project) return problem(422, `the ${role} token is workspace-wide; omit project_id`, "invalid");
  if (project && project !== "proj-a") return problem(404, "no such project", "not_found");
  return { project };
}

/** auth.SESSION_ROLES: the §7 role a signed-in member's workspace role serves under. */
const SESSION_ROLES: Record<string, string> = { owner: "admin", admin: "admin", member: "operator", viewer: "viewer" };
const RANK: Record<string, number> = { viewer: 0, member: 1, admin: 2, owner: 3 };
const ADMIN_MANAGED = ["member", "viewer"];

/** principals.can and _rule for changeMemberRole and removeMember, as Decision.require answers
 * them: 409 for last_owner, 403 otherwise; null when allowed. */
function memberRefusal(actor: (typeof members)[number] | undefined, target: (typeof members)[number], to?: string) {
  if (!actor) return problem(403, "the principal is not a member of this workspace", "not_a_member");
  if (!["owner", "admin"].includes(actor.role)) return problem(403, `role ${JSON.stringify(actor.role)} may not change members`, "role");
  if (actor.project_scope !== null) return problem(403, `the principal writes only within project ${JSON.stringify(actor.project_scope)}`, "out_of_scope");
  const lastOwner = target.role === "owner" && members.filter((x) => x.role === "owner").every((x) => x.principal_id === target.principal_id);
  if (to !== undefined) {
    if (!(to in RANK)) return problem(422, "no such role", "invalid");
    if (actor.role !== "owner" && !(ADMIN_MANAGED.includes(target.role) && ADMIN_MANAGED.includes(to)))
      return problem(403, `a ${actor.role} changes roles only between member and viewer, not '${target.role}' to '${to}'`, "above_changer");
    if (lastOwner && to !== "owner") return problem(409, "the workspace's last owner cannot be demoted", "last_owner");
  } else {
    if (actor.role !== "owner" && !ADMIN_MANAGED.includes(target.role)) return problem(403, `a ${actor.role} may not remove a '${target.role}'`, "above_changer");
    if (lastOwner) return problem(409, "the workspace's last owner cannot be removed", "last_owner");
  }
  return null;
}

/** The fake API for a caller: a signed-in session is the member ME, its role and project scope
 * read from `members` at each request (auth.authenticate_session), never given apart from it;
 * a break-glass session is the admin binding rb-admin's token. */
function accessApi(session: "signed-in" | "break-glass" = "signed-in") {
  // A signed-in person holds the cookie and no token; a break-glass session holds the token.
  if (session === "signed-in") sessionStorage.removeItem("sortyard.token");
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const headers = (init?.headers ?? {}) as Record<string, string>;
    const bearer = headers.Authorization;
    const method = init?.method ?? "GET";
    const named = (headers["X-Sortyard-Console"] ?? "").trim();
    // routing.route: a write the cookie authenticates without the console header is refused
    // before the session is read (403 csrf).
    if (!bearer && session === "signed-in" && method !== "GET" && !named)
      return problem(403, "a request authenticated by the session cookie needs the X-Sortyard-Console header", "csrf");
    if (bearer ? bearer !== "Bearer sy_secret" : session !== "signed-in") return problem(401, "unknown or expired token", "unauthenticated");
    const me = members.find((x) => x.principal_id === cookie);
    if (!bearer && !me) return problem(401, "unknown or expired token", "unauthenticated");
    // routing._caller: by the cookie, a request names the principal the tab checked; another
    // one, or "1" (the console before its check) on a write, is 401 session_changed, whatever
    // the session's role (and the console goes back to sign-in).
    if (!bearer && named !== me!.principal_id && (method !== "GET" || named !== "1"))
      return problem(401, "the session cookie is not the session this console checked", "session_changed");
    const role = bearer ? bindings.find((b) => b.id === "rb-admin")!.role : SESSION_ROLES[me!.role];
    const own = bearer ? null : me!.project_scope;
    if (url === "/v1/session")
      return Response.json({
        workspace_id: "ws-1",
        role,
        project_id: own,
        expires_at: "x",
        actor: { kind: "operator", id: bearer ? "rb-admin" : me!.principal_id },
      });
    if (url.endsWith("/item-projects")) return Response.json({ items: [] });
    if (url.endsWith("/provider-config")) return Response.json({ items: [] });
    // The open console keeping its session alive: no action of this screen.
    if (url === "/v1/session/extend") return Response.json({ expires_at: "x" });
    if (method !== "GET") calls.push(`${method} ${url}${init?.body ? ` ${init.body}` : ""}`);
    const person = ["admin", "operator", "viewer"].includes(role);
    const forbidden = (reason = "role") => problem(403, "not permitted", reason);
    const later = (bucket: "members" | "tokens", body: unknown) =>
      gate ? new Promise<Response>((done) => gate![bucket].push(() => done(Response.json(body)))) : Response.json(body);
    if (url === `${WS}/members` && method === "GET") return person ? later("members", { items: [...members] }) : forbidden();
    let m = url.match(/^\/v1\/workspaces\/ws-1\/members\/([\w-]+)$/);
    if (m) {
      if (role !== "admin") return forbidden();
      // members.py: only a person's own signed-in session, never a bearer token (the session's
      // principal is checked above, by the console header).
      if (bearer) return problem(403, "only a person's signed-in session changes or removes a member", "session_required");
      const i = members.findIndex((x) => x.principal_id === m![1]);
      if (i < 0) return problem(404, "no such member", "not_found");
      const to = method === "DELETE" ? undefined : JSON.parse(String(init?.body)).role;
      const no = memberRefusal(me, members[i], to);
      if (no) return no;
      if (method === "DELETE") {
        members.splice(i, 1);
        return new Response(null, { status: 204 });
      }
      members[i] = { ...members[i], role: to };
      return Response.json(members[i]);
    }
    // tokens._visible: a project-scoped caller knows of its project's bindings (an admin also of
    // the workspace-wide ones holding a live token of its project); any other is as absent.
    const visible = (b: Binding) =>
      own === null ||
      (b.scope.kind === "project"
        ? b.scope.ref === own
        : role === "admin" && (tokens[b.id] ?? []).some((t) => !t.revoked && t.project_id === own));
    m = url.match(/^\/v1\/workspaces\/ws-1\/role-bindings(?:\?cursor=(\d+))?$/);
    if (m && method === "GET") {
      if (!person) return forbidden();
      // One binding a page, so a long list takes many pages.
      const at = Number(m[1] ?? 0);
      const shown = bindings.filter(visible);
      return Response.json({ items: shown.slice(at, at + 1), next_cursor: at + 1 < shown.length ? String(at + 1) : null });
    }
    m = url.match(/^\/v1\/workspaces\/ws-1\/role-bindings\/([\w-]+)\/(tokens|operator-tokens)(?:\/([\w-]+))?$/);
    if (m) {
      const [, rb, path, tid] = m;
      const b = bindings.find((x) => x.id === rb);
      if (!b || !visible(b)) return problem(404, "no role binding in this workspace", "not_found");
      const live = (tokens[rb] ??= []);
      // On a workspace-wide binding a project-scoped caller reaches its project's tokens only.
      const reach = (t: Tok) => own === null || b.scope.kind === "project" || t.project_id === own;
      if (method === "GET" && path === "tokens" && !tid)
        return person ? later("tokens", { items: live.filter((t) => !t.revoked && reach(t)).map(listed) }) : forbidden();
      if (role !== "admin") return forbidden();
      if (method === "DELETE" && tid) {
        const t = live.find((x) => x.id === tid);
        if (!t || !reach(t)) return problem(404, "no such token", "not_found");
        if (t.revoked) return problem(409, "already revoked", "already_revoked");
        t.revoked = true;
        return Response.json({ ...listed(t), revoked_at: "2026-12-17T12:00:00Z" });
      }
      if (method === "POST") {
        const body = JSON.parse(String(init?.body));
        const operator = path === "operator-tokens";
        let project: string | null = null;
        // auth.issue_operator_token / issue_service_account_token: a project-scoped admin issues
        // only what is confined to its project, whatever bindings it can see (403 project_scope).
        const confined = (to: string | null) =>
          own !== null && to !== own ? problem(403, `this admin is confined to project ${JSON.stringify(own)}`, "project_scope") : null;
        if (operator) {
          if (!["admin", "operator", "viewer", "filer"].includes(b.role)) return problem(409, "not an operator binding", "not_an_operator_binding");
          const no = confined(b.scope.kind === "project" ? (b.scope.ref ?? null) : null);
          if (no) return no;
        } else {
          if (b.role !== "agent-service-account") return problem(409, "not a service-account binding", "not_a_service_account");
          const checked = serviceAccountRefusal(b, body);
          if (checked instanceof Response) return checked;
          project = checked.project;
          const no = confined(body.agent_role === "build-worker" ? (STAGE_RUNS[body.stage_run_id] ?? null) : project);
          if (no) return no;
        }
        const n = Object.values(tokens).flat().length + 1;
        const t: Tok = {
          ...tok(`tok-${n}`, `sy_ISSUED-${n}-shown-once-value`, body.on_behalf_of),
          kind: operator ? "operator" : "service-account",
          role: operator ? "admin" : body.agent_role,
          break_glass: operator,
          on_behalf_of: operator ? { kind: "human", id: body.on_behalf_of } : null,
          project_id: project,
          stage_run_id: body.stage_run_id ?? null,
        };
        live.push(t);
        issued.push(t.value);
        return operator
          ? Response.json({ token: t.value, token_id: t.id, role: "admin", role_binding_id: rb, on_behalf_of: t.on_behalf_of, break_glass: true, expires_at: t.expires_at }, { status: 201 })
          : Response.json({ token: t.value, agent_role: body.agent_role, expires_at: t.expires_at }, { status: 201 });
      }
    }
    return problem(404, "no such route", "not_found");
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

async function openAccess(): Promise<HTMLElement> {
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  fireEvent.click(await screen.findByRole("button", { name: "Access" }));
  const page = await screen.findByRole("region", { name: /op-admin · admin/ });
  await screen.findByRole("listitem", { name: "pr-alice" });
  await within(page).findByRole("listitem", { name: "Token tok-1" });
  return page;
}

const BADGE = "[data-slot=badge]";
const shownText = () =>
  [
    document.body.textContent ?? "",
    ...Array.from(document.querySelectorAll("input, textarea")).map((e) => (e as HTMLInputElement).value),
  ].join("\n");
/** No token value on the page, except `except` (the one open dialog's). */
const noValueOnPage = (except?: string) => {
  const shown = shownText();
  for (const value of [HELD_VALUE, ...issued].filter((v) => v !== except)) expect(shown).not.toContain(value);
};

test("CASE 1: an admin sees members with roles and bindings with their tokens, and no token value", async () => {
  seedAccess();
  accessApi();
  const card = await openAccess();
  const members = screen.getByRole("region", { name: "Members" });
  expect(within(within(members).getByRole("listitem", { name: "pr-alice" })).getByText("owner", { selector: BADGE })).toBeTruthy();
  expect(within(within(members).getByRole("listitem", { name: "pr-bob" })).getByText("member", { selector: BADGE })).toBeTruthy();
  expect(within(within(members).getByRole("listitem", { name: "pr-carol" })).getByText("project proj-a")).toBeTruthy();
  const t = within(card).getByRole("listitem", { name: "Token tok-1" });
  expect(within(t).getByText("break-glass")).toBeTruthy();
  expect(within(t).getByText(/for Alice/)).toBeTruthy();
  expect(await screen.findByText("No live tokens.")).toBeTruthy();
  expect(screen.getByRole("region", { name: /sa-conductor · agent-service-account/ })).toBeTruthy();
  noValueOnPage();
});

test("CASE 1: every page of role bindings is listed, with its tokens", async () => {
  seedAccess();
  for (let i = 0; i < 60; i++) bindings.push(binding(`rb-x${i}`, "operator", `op-x${i}`, "operator"));
  tokens["rb-x59"] = [tok("tok-last", HELD_VALUE, "Zed")];
  accessApi();
  await openAccess();
  const last = await screen.findByRole("region", { name: /op-x59 · operator/ });
  expect(await within(last).findByRole("listitem", { name: "Token tok-last" })).toBeTruthy();
  expect(screen.getAllByRole("region", { name: /·/ })).toHaveLength(62);
  noValueOnPage();
});

test("CASE 2: role change, removal and revoke each ask first; cancel calls nothing; a refusal shows its reason", async () => {
  seedAccess();
  accessApi();
  const card = await openAccess();
  const bob = () => screen.getByRole("listitem", { name: "pr-bob" });

  // Change a role: cancel sends nothing, then confirm sends the PATCH.
  fireEvent.change(within(bob()).getByLabelText("Role for pr-bob"), { target: { value: "viewer" } });
  fireEvent.click(within(bob()).getByRole("button", { name: "Change role of pr-bob" }));
  expect(within(bob()).getByRole("alertdialog").textContent).toContain("Change pr-bob from member to viewer?");
  fireEvent.click(within(bob()).getByRole("button", { name: "Cancel" }));
  expect(calls).toEqual([]);
  fireEvent.change(within(bob()).getByLabelText("Role for pr-bob"), { target: { value: "viewer" } });
  fireEvent.click(within(bob()).getByRole("button", { name: "Change role of pr-bob" }));
  fireEvent.click(within(bob()).getByRole("button", { name: "Yes, make pr-bob viewer" }));
  expect((await screen.findByRole("status")).textContent).toContain("pr-bob is now viewer.");
  expect(calls).toEqual([`PATCH ${WS}/members/pr-bob {"role":"viewer"}`]);
  await waitFor(() => expect(within(bob()).getByText("viewer", { selector: BADGE })).toBeTruthy());

  // Remove: cancel, then confirm.
  calls = [];
  fireEvent.click(within(bob()).getByRole("button", { name: "Remove pr-bob" }));
  fireEvent.click(within(bob()).getByRole("button", { name: "Cancel" }));
  expect(calls).toEqual([]);
  fireEvent.click(within(bob()).getByRole("button", { name: "Remove pr-bob" }));
  fireEvent.click(within(bob()).getByRole("button", { name: "Yes, remove pr-bob" }));
  await waitFor(() => expect(screen.queryByRole("listitem", { name: "pr-bob" })).toBeNull());
  expect(calls).toEqual([`DELETE ${WS}/members/pr-bob`]);

  // A refusal is shown with its reason, and changes nothing: ME is an admin (not an owner), so
  // the API refuses its removal of an owner as principals.can does, 403 above_changer.
  calls = [];
  const alice = screen.getByRole("listitem", { name: "pr-alice" });
  fireEvent.click(within(alice).getByRole("button", { name: "Remove pr-alice" }));
  fireEvent.click(within(alice).getByRole("button", { name: "Yes, remove pr-alice" }));
  const refused = await screen.findByRole("alert");
  expect(refused.textContent).toContain("a admin may not remove a 'owner'");
  expect(refused.textContent).toContain("above_changer");
  expect(calls).toEqual([`DELETE ${WS}/members/pr-alice`]);
  expect(screen.getByRole("listitem", { name: "pr-alice" })).toBeTruthy();
  expect(members.map((x) => x.principal_id)).toContain("pr-alice");

  // Revoke: cancel, then confirm; the token leaves the list.
  calls = [];
  const t = within(card).getByRole("listitem", { name: "Token tok-1" });
  fireEvent.click(within(t).getByRole("button", { name: "Revoke tok-1" }));
  fireEvent.click(within(t).getByRole("button", { name: "Cancel" }));
  expect(calls).toEqual([]);
  fireEvent.click(within(t).getByRole("button", { name: "Revoke tok-1" }));
  fireEvent.click(within(t).getByRole("button", { name: "Yes, revoke tok-1" }));
  await waitFor(() => expect(within(card).queryByRole("listitem", { name: "Token tok-1" })).toBeNull());
  expect(calls).toEqual([`DELETE ${WS}/role-bindings/rb-admin/tokens/tok-1`]);
  expect((await screen.findByRole("status")).textContent).toContain("Token tok-1 was revoked.");
  noValueOnPage();
});

test("CASE 2: refreshes answered out of order never put back a revoked token or a removed member", async () => {
  seedAccess();
  tokens["rb-admin"].push(tok("tok-9", HELD_VALUE, "Bea"));
  accessApi();
  const card = await openAccess();
  await within(card).findByRole("listitem", { name: "Token tok-9" });
  gate = { members: [], tokens: [] };
  const confirm = (scope: HTMLElement, open: string, yes: string) => {
    fireEvent.click(within(scope).getByRole("button", { name: open }));
    fireEvent.click(within(scope).getByRole("button", { name: yes }));
  };
  // Two revokes; the first's refresh (still listing tok-9) answers after the second's.
  confirm(within(card).getByRole("listitem", { name: "Token tok-1" }), "Revoke tok-1", "Yes, revoke tok-1");
  await waitFor(() => expect(gate!.tokens).toHaveLength(1));
  confirm(within(card).getByRole("listitem", { name: "Token tok-9" }), "Revoke tok-9", "Yes, revoke tok-9");
  await waitFor(() => expect(gate!.tokens).toHaveLength(2));
  gate.tokens[1]();
  await within(card).findByText("No live tokens.");
  gate.tokens[0]();
  // Two removals, the same way.
  confirm(screen.getByRole("listitem", { name: "pr-bob" }), "Remove pr-bob", "Yes, remove pr-bob");
  await waitFor(() => expect(gate!.members).toHaveLength(1));
  confirm(screen.getByRole("listitem", { name: "pr-carol" }), "Remove pr-carol", "Yes, remove pr-carol");
  await waitFor(() => expect(gate!.members).toHaveLength(2));
  gate.members[1]();
  await waitFor(() => expect(screen.queryByRole("listitem", { name: "pr-carol" })).toBeNull());
  gate.members[0]();
  await new Promise((r) => setTimeout(r, 20));
  expect(within(card).queryByRole("listitem", { name: /Token tok-/ })).toBeNull();
  expect(within(card).getByText("No live tokens.")).toBeTruthy();
  expect(screen.queryByRole("listitem", { name: "pr-bob" })).toBeNull();
  expect(screen.queryByRole("listitem", { name: "pr-carol" })).toBeNull();
  expect(screen.queryByRole("button", { name: /Revoke tok-/ })).toBeNull();
});

test("CASE 2: a break-glass admin token is not offered member changes, which need a signed-in session", async () => {
  seedAccess();
  accessApi("break-glass");
  const card = await openAccess();
  const members = screen.getByRole("region", { name: "Members" });
  expect(within(members).queryAllByRole("button")).toEqual([]);
  expect(screen.getByText(/needs your own signed-in session/)).toBeTruthy();
  // Token actions are an admin's, whatever the session.
  expect(within(card).getByRole("button", { name: "Revoke tok-1" })).toBeTruthy();
  expect(calls).toEqual([]);
});

test("CASE 3: an issued token's value is shown once with a copy control, and gone after the dialog closes", async () => {
  seedAccess();
  const writeText = vi.fn(async () => {});
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  accessApi();
  const card = await openAccess();
  fireEvent.click(within(card).getByRole("button", { name: "Issue token for op-admin" }));
  fireEvent.change(within(card).getByLabelText("On behalf of"), { target: { value: "Dana" } });
  fireEvent.click(within(card).getByRole("button", { name: "Issue" }));
  const dialog = await within(card).findByRole("dialog", { name: "New token" });
  const first = issued[0];
  expect((within(dialog).getByLabelText("Token value") as HTMLInputElement).value).toBe(first);
  noValueOnPage(first);
  expect(calls).toEqual([`POST ${WS}/role-bindings/rb-admin/operator-tokens {"on_behalf_of":"Dana"}`]);
  fireEvent.click(within(dialog).getByRole("button", { name: "Copy token" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith(first));
  fireEvent.click(within(dialog).getByRole("button", { name: "Done" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  // The new token is listed by its id, never its value, and nothing shows the value again.
  const listedTok = await within(card).findByRole("listitem", { name: "Token tok-2" });
  expect(within(listedTok).getByText(/for Dana/)).toBeTruthy();
  noValueOnPage();

  // A service-account binding issues by agent role, confined as the API requires: a sensor on a
  // workspace-wide binding names its project, a build-worker its stage run.
  const agent = screen.getByRole("region", { name: /sa-conductor/ });
  fireEvent.click(within(agent).getByRole("button", { name: "Issue token for sa-conductor" }));
  fireEvent.change(within(agent).getByLabelText("Agent role"), { target: { value: "sensor" } });
  expect((within(agent).getByRole("button", { name: "Issue" }) as HTMLButtonElement).disabled).toBe(true);
  // An unscoped sensor issue is never sent (the fake, like the API, would refuse it 422).
  const before = calls.length;
  fireEvent.click(within(agent).getByRole("button", { name: "Issue" }));
  expect(calls).toHaveLength(before);
  const unscoped = await fetch(`${WS}/role-bindings/rb-agent/tokens`, {
    method: "POST",
    headers: { "X-Sortyard-Console": ME, "Content-Type": "application/json" },
    body: JSON.stringify({ agent_role: "sensor" }),
  });
  // As the API answers it: an OpenAPI Problem (type, title, status) as application/problem+json.
  expect([unscoped.status, unscoped.headers.get("Content-Type")]).toEqual([422, "application/problem+json"]);
  expect(await unscoped.json()).toMatchObject({ type: "about:blank", title: expect.any(String), status: 422, reason_code: "invalid" });
  calls.pop();
  fireEvent.change(within(agent).getByLabelText("Project"), { target: { value: "proj-a" } });
  fireEvent.click(within(agent).getByRole("button", { name: "Issue" }));
  const again = await within(agent).findByRole("dialog", { name: "New token" });
  const second = issued[1];
  expect(second).not.toBe(first);
  expect(calls.at(-1)).toBe(`POST ${WS}/role-bindings/rb-agent/tokens {"agent_role":"sensor","project_id":"proj-a"}`);
  // Only this issue's value is on the page, never the earlier one.
  expect((within(again).getByLabelText("Token value") as HTMLInputElement).value).toBe(second);
  noValueOnPage(second);
  fireEvent.click(within(again).getByRole("button", { name: "Done" }));
  await within(agent).findByRole("listitem", { name: "Token tok-3" });
  noValueOnPage();

  fireEvent.click(within(agent).getByRole("button", { name: "Issue token for sa-conductor" }));
  fireEvent.change(within(agent).getByLabelText("Agent role"), { target: { value: "build-worker" } });
  expect(within(agent).queryByLabelText(/Project/)).toBeNull();
  fireEvent.change(within(agent).getByLabelText("Stage run"), { target: { value: "sr-1" } });
  fireEvent.click(within(agent).getByRole("button", { name: "Issue" }));
  const third = await within(agent).findByRole("dialog", { name: "New token" });
  expect(calls.at(-1)).toBe(`POST ${WS}/role-bindings/rb-agent/tokens {"agent_role":"build-worker","stage_run_id":"sr-1"}`);
  expect((within(third).getByLabelText("Token value") as HTMLInputElement).value).toBe(issued[2]);
  noValueOnPage(issued[2]);
  fireEvent.click(within(third).getByRole("button", { name: "Done" }));
  await within(agent).findByRole("listitem", { name: "Token tok-4" });
  noValueOnPage();
  expect(screen.queryByRole("alert")).toBeNull();
});

for (const role of ["operator", "viewer"])
  test(`CASE 4: a${role === "operator" ? "n" : ""} ${role} session sees the lists, tokens included, with no action controls`, async () => {
    seedAccess();
    tokens["rb-agent"] = [{ ...tok("tok-sa", HELD_VALUE, ""), kind: "service-account", role: "sensor", break_glass: false, on_behalf_of: null, project_id: "proj-a" }];
    // The session's role is ME's membership's: a member serves as operator, a viewer as viewer.
    const mine = members.find((x) => x.principal_id === ME)!;
    mine.role = role === "operator" ? "member" : "viewer";
    accessApi();
    const card = await openAccess();
    const memberList = screen.getByRole("region", { name: "Members" });
    expect(within(memberList).getAllByRole("listitem").map((li) => li.getAttribute("aria-label"))).toEqual([
      "pr-alice",
      "pr-bob",
      "pr-carol",
      ME,
    ]);
    expect(within(memberList).queryAllByRole("button")).toEqual([]);
    expect(within(memberList).queryAllByRole("combobox")).toEqual([]);
    // The bindings' live tokens are listed, read only.
    expect(within(within(card).getByRole("listitem", { name: "Token tok-1" })).getByText(/for Alice/)).toBeTruthy();
    const agent = screen.getByRole("region", { name: /sa-conductor/ });
    expect(await within(agent).findByRole("listitem", { name: "Token tok-sa" })).toBeTruthy();
    for (const region of screen.getAllByRole("region", { name: /·/ })) expect(within(region).queryAllByRole("button")).toEqual([]);
    expect(screen.queryByRole("button", { name: /Issue|Revoke|Remove|Change role/ })).toBeNull();
    expect(screen.queryByText(/Tokens could not be listed/)).toBeNull();
    expect(calls).toEqual([]);
    noValueOnPage();
  });

test("CASE 3: a project-scoped admin is refused a workspace-wide token on a binding it can see (403 project_scope)", async () => {
  seedAccess();
  // ME is an admin confined to proj-a; the workspace-wide service-account binding is visible to it
  // because it holds a live token of proj-a.
  members.find((x) => x.principal_id === ME)!.project_scope = "proj-a";
  tokens["rb-agent"] = [{ ...tok("tok-sa", HELD_VALUE, ""), kind: "service-account", role: "sensor", break_glass: false, on_behalf_of: null, project_id: "proj-a" }];
  accessApi();
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  fireEvent.click(await screen.findByRole("button", { name: "Access" }));
  const agent = await screen.findByRole("region", { name: /sa-conductor/ });
  expect(await within(agent).findByRole("listitem", { name: "Token tok-sa" })).toBeTruthy();
  expect(screen.queryByRole("region", { name: /op-admin/ })).toBeNull();
  const send = (path: string, body: unknown) =>
    fetch(`${WS}/role-bindings/${path}`, { method: "POST", headers: { "X-Sortyard-Console": ME, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  // A conductor is workspace-wide: the caller's project confinement refuses it, whatever it sees.
  for (const [path, body] of [
    ["rb-agent/tokens", { agent_role: "conductor" }],
    ["rb-agent/tokens", { agent_role: "notifier" }],
  ] as const) {
    const res = await send(path, body);
    expect([res.status, (await res.json()).reason_code]).toEqual([403, "project_scope"]);
  }
  // Its own project's sensor token is issued.
  expect((await send("rb-agent/tokens", { agent_role: "sensor", project_id: "proj-a" })).status).toBe(201);
});

test("CASE 3: a tab whose cookie now holds another person's session is sent back to sign-in, not served", async () => {
  seedAccess();
  const fn = accessApi();
  // The console opened Access with each request naming the checked principal (the fake refuses any other).
  const card = await openAccess();
  // The API's rules at the boundary: another principal named, or "1" on a write, is 401 session_changed.
  for (const [method, named] of [["GET", "pr-bob"], ["GET", ""], ["DELETE", "1"], ["DELETE", "pr-bob"]] as const) {
    const res = await fetch(method === "GET" ? `${WS}/members` : `${WS}/members/pr-bob`, {
      ...(method === "GET" ? {} : { method }),
      headers: named ? { "X-Sortyard-Console": named } : {},
    });
    const body = await res.json();
    expect([method, named, res.status, body.reason_code]).toEqual([method, named, 401, "session_changed"]);
  }
  expect(members.map((x) => x.principal_id)).toContain("pr-bob");
  calls = [];
  // Another person signs in in another tab: this tab's next write is refused and it signs out.
  cookie = "pr-bob";
  const t = within(card).getByRole("listitem", { name: "Token tok-1" });
  fireEvent.click(within(t).getByRole("button", { name: "Revoke tok-1" }));
  fireEvent.click(within(t).getByRole("button", { name: "Yes, revoke tok-1" }));
  await waitFor(() => expect(screen.queryByRole("region", { name: /op-admin · admin/ })).toBeNull());
  expect(screen.queryByRole("region", { name: "Members" })).toBeNull();
  expect(fn.mock.calls.some(([u, init]) => u === `${WS}/role-bindings/rb-admin/tokens/tok-1` && init?.method === "DELETE")).toBe(true);
  expect(tokens["rb-admin"][0].revoked).toBe(false);
});
