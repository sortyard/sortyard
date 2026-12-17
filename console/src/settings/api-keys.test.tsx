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
// spec/openapi.json describes them. It holds every token's value, which only an issue's answer
// carries, so the test can check no value reaches the page except in the shown-once dialog.
const WS = "/v1/workspaces/ws-1";
const HELD_VALUE = "sy_op_HELD-token-value-never-listed";
const ISSUED_VALUE = "sy_op_ISSUED-shown-once-value";
type Tok = { id: string; kind: string; role: string; issued_at: string; expires_at: string; break_glass: boolean; on_behalf_of: { kind: string; id: string } | null; value: string; revoked: boolean };
let members: { workspace_id: string; principal_id: string; role: string; project_scope: string | null }[];
let tokens: Record<string, Tok[]>;
let calls: string[];
let refuse: Record<string, { status: number; reason: string; detail: string }>;

const BINDINGS = [
  { id: "rb-admin", workspace_id: "ws-1", principal: { kind: "operator", id: "op-admin" }, role: "admin", scope: { kind: "workspace" } },
  { id: "rb-agent", workspace_id: "ws-1", principal: { kind: "agent", id: "sa-conductor" }, role: "agent-service-account", scope: { kind: "workspace" } },
];

function seedAccess() {
  members = [
    { workspace_id: "ws-1", principal_id: "pr-alice", role: "owner", project_scope: null },
    { workspace_id: "ws-1", principal_id: "pr-bob", role: "member", project_scope: null },
    { workspace_id: "ws-1", principal_id: "pr-carol", role: "viewer", project_scope: "proj-a" },
  ];
  tokens = {
    "rb-admin": [
      { id: "tok-1", kind: "operator", role: "admin", issued_at: "2026-12-17T08:00:00Z", expires_at: "2026-12-17T20:00:00Z", break_glass: true, on_behalf_of: { kind: "human", id: "Alice" }, value: HELD_VALUE, revoked: false },
    ],
    "rb-agent": [],
  };
  calls = [];
  refuse = {};
}

const listed = (t: Tok) => {
  const { value: _v, revoked: _r, ...rest } = t;
  return rest;
};

function accessApi(role: string) {
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role, project_id: null, expires_at: "x" });
    if (url.endsWith("/item-projects")) return Response.json({ items: [] });
    if (url.endsWith("/provider-config")) return Response.json({ items: [] });
    if (method !== "GET") calls.push(`${method} ${url}${init?.body ? ` ${init.body}` : ""}`);
    const r = refuse[`${method} ${url}`];
    if (r) return Response.json({ title: "Refused", status: r.status, detail: r.detail, reason_code: r.reason }, { status: r.status });
    const forbidden = () => Response.json({ title: "Forbidden", status: 403, detail: "admin only" }, { status: 403 });
    if (url === `${WS}/members` && method === "GET") return Response.json({ items: members });
    let m = url.match(/^\/v1\/workspaces\/ws-1\/members\/([\w-]+)$/);
    if (m) {
      if (role !== "admin") return forbidden();
      const i = members.findIndex((x) => x.principal_id === m![1]);
      if (i < 0) return Response.json({ title: "Not Found", status: 404 }, { status: 404 });
      if (method === "DELETE") {
        members.splice(i, 1);
        return new Response(null, { status: 204 });
      }
      members[i] = { ...members[i], role: JSON.parse(String(init?.body)).role };
      return Response.json(members[i]);
    }
    if (url === `${WS}/role-bindings` && method === "GET") return Response.json({ items: BINDINGS, next_cursor: null });
    m = url.match(/^\/v1\/workspaces\/ws-1\/role-bindings\/([\w-]+)\/(tokens|operator-tokens)(?:\/([\w-]+))?$/);
    if (m) {
      if (role !== "admin") return forbidden();
      const [, rb, path, tid] = m;
      const live = tokens[rb];
      if (method === "GET" && path === "tokens" && !tid) return Response.json({ items: live.filter((t) => !t.revoked).map(listed) });
      if (method === "DELETE" && tid) {
        const t = live.find((x) => x.id === tid);
        if (!t) return Response.json({ title: "Not Found", status: 404 }, { status: 404 });
        t.revoked = true;
        return Response.json({ ...listed(t), revoked_at: "2026-12-17T12:00:00Z" });
      }
      if (method === "POST") {
        const body = JSON.parse(String(init?.body));
        const t: Tok = {
          id: `tok-${Object.values(tokens).flat().length + 1}`,
          kind: path === "operator-tokens" ? "operator" : "service-account",
          role: path === "operator-tokens" ? "admin" : body.agent_role,
          issued_at: "2026-12-17T12:00:00Z",
          expires_at: "2026-12-18T00:00:00Z",
          break_glass: path === "operator-tokens",
          on_behalf_of: path === "operator-tokens" ? { kind: "human", id: body.on_behalf_of } : null,
          value: ISSUED_VALUE,
          revoked: false,
        };
        live.push(t);
        return path === "operator-tokens"
          ? Response.json({ token: t.value, token_id: t.id, role: "admin", role_binding_id: rb, on_behalf_of: t.on_behalf_of, break_glass: true, expires_at: t.expires_at }, { status: 201 })
          : Response.json({ token: t.value, agent_role: body.agent_role, expires_at: t.expires_at }, { status: 201 });
      }
    }
    return new Response("{}", { status: 404 });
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
  return page;
}

const BADGE = "[data-slot=badge]";
const noValueOnPage = () => {
  const shown = [
    document.body.textContent ?? "",
    ...Array.from(document.querySelectorAll("input, textarea")).map((e) => (e as HTMLInputElement).value),
  ].join("\n");
  expect(shown).not.toContain(HELD_VALUE);
  expect(shown).not.toContain(ISSUED_VALUE);
};

test("CASE 1: an admin sees members with roles and bindings with their tokens, and no token value", async () => {
  seedAccess();
  accessApi("admin");
  const card = await openAccess();
  const members = screen.getByRole("region", { name: "Members" });
  expect(within(within(members).getByRole("listitem", { name: "pr-alice" })).getByText("owner", { selector: BADGE })).toBeTruthy();
  expect(within(within(members).getByRole("listitem", { name: "pr-bob" })).getByText("member", { selector: BADGE })).toBeTruthy();
  expect(within(within(members).getByRole("listitem", { name: "pr-carol" })).getByText("project proj-a")).toBeTruthy();
  const tok = await within(card).findByRole("listitem", { name: "Token tok-1" });
  expect(within(tok).getByText("break-glass")).toBeTruthy();
  expect(within(tok).getByText(/for Alice/)).toBeTruthy();
  expect(await screen.findByText("No live tokens.")).toBeTruthy();
  expect(screen.getByRole("region", { name: /sa-conductor · agent-service-account/ })).toBeTruthy();
  noValueOnPage();
});

test("CASE 2: role change, removal and revoke each ask first; cancel calls nothing; a refusal shows its reason", async () => {
  seedAccess();
  accessApi("admin");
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

  // A refusal is shown with its reason, and changes nothing.
  calls = [];
  refuse[`DELETE ${WS}/members/pr-alice`] = { status: 409, reason: "last_owner", detail: "the last owner cannot be removed" };
  const alice = screen.getByRole("listitem", { name: "pr-alice" });
  fireEvent.click(within(alice).getByRole("button", { name: "Remove pr-alice" }));
  fireEvent.click(within(alice).getByRole("button", { name: "Yes, remove pr-alice" }));
  const refused = await screen.findByRole("alert");
  expect(refused.textContent).toContain("the last owner cannot be removed");
  expect(refused.textContent).toContain("last_owner");
  expect(screen.getByRole("listitem", { name: "pr-alice" })).toBeTruthy();

  // Revoke: cancel, then confirm; the token leaves the list.
  calls = [];
  const tok = await within(card).findByRole("listitem", { name: "Token tok-1" });
  fireEvent.click(within(tok).getByRole("button", { name: "Revoke tok-1" }));
  fireEvent.click(within(tok).getByRole("button", { name: "Cancel" }));
  expect(calls).toEqual([]);
  fireEvent.click(within(tok).getByRole("button", { name: "Revoke tok-1" }));
  fireEvent.click(within(tok).getByRole("button", { name: "Yes, revoke tok-1" }));
  await waitFor(() => expect(within(card).queryByRole("listitem", { name: "Token tok-1" })).toBeNull());
  expect(calls).toEqual([`DELETE ${WS}/role-bindings/rb-admin/tokens/tok-1`]);
  expect((await screen.findByRole("status")).textContent).toContain("Token tok-1 was revoked.");
  noValueOnPage();
});

test("CASE 3: an issued token's value is shown once with a copy control, and gone after the dialog closes", async () => {
  seedAccess();
  const writeText = vi.fn(async () => {});
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  accessApi("admin");
  const card = await openAccess();
  await within(card).findByRole("listitem", { name: "Token tok-1" });
  fireEvent.click(within(card).getByRole("button", { name: "Issue token for op-admin" }));
  fireEvent.change(within(card).getByLabelText("On behalf of"), { target: { value: "Dana" } });
  fireEvent.click(within(card).getByRole("button", { name: "Issue" }));
  const dialog = await within(card).findByRole("dialog", { name: "New token" });
  expect((within(dialog).getByLabelText("Token value") as HTMLInputElement).value).toBe(ISSUED_VALUE);
  expect(calls).toEqual([`POST ${WS}/role-bindings/rb-admin/operator-tokens {"on_behalf_of":"Dana"}`]);
  fireEvent.click(within(dialog).getByRole("button", { name: "Copy token" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledWith(ISSUED_VALUE));
  fireEvent.click(within(dialog).getByRole("button", { name: "Done" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  // The new token is listed by its id, never its value, and nothing shows the value again.
  const listedTok = await within(card).findByRole("listitem", { name: "Token tok-2" });
  expect(within(listedTok).getByText(/for Dana/)).toBeTruthy();
  noValueOnPage();
  for (const input of Array.from(document.querySelectorAll("input")))
    expect((input as HTMLInputElement).value).not.toContain(ISSUED_VALUE);

  // A service-account binding issues by agent role, under the same rule.
  const agent = screen.getByRole("region", { name: /sa-conductor/ });
  fireEvent.click(within(agent).getByRole("button", { name: "Issue token for sa-conductor" }));
  fireEvent.change(within(agent).getByLabelText("Agent role"), { target: { value: "sensor" } });
  fireEvent.click(within(agent).getByRole("button", { name: "Issue" }));
  const again = await within(agent).findByRole("dialog", { name: "New token" });
  expect(calls.at(-1)).toBe(`POST ${WS}/role-bindings/rb-agent/tokens {"agent_role":"sensor"}`);
  fireEvent.click(within(again).getByRole("button", { name: "Done" }));
  await within(agent).findByRole("listitem", { name: "Token tok-3" });
  noValueOnPage();
});

for (const role of ["operator", "viewer"])
  test(`CASE 4: a${role === "operator" ? "n" : ""} ${role} session sees the lists with no action controls`, async () => {
    seedAccess();
    accessApi(role);
    const card = await openAccess();
    const members = screen.getByRole("region", { name: "Members" });
    expect(within(members).getAllByRole("listitem").map((li) => li.getAttribute("aria-label"))).toEqual([
      "pr-alice",
      "pr-bob",
      "pr-carol",
    ]);
    expect(within(members).queryAllByRole("button")).toEqual([]);
    expect(within(members).queryAllByRole("combobox")).toEqual([]);
    for (const region of screen.getAllByRole("region", { name: /·/ })) expect(within(region).queryAllByRole("button")).toEqual([]);
    expect(within(card).getByText("Tokens are listed to admins only.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Issue|Revoke|Remove|Change role/ })).toBeNull();
    expect(calls).toEqual([]);
    noValueOnPage();
  });
