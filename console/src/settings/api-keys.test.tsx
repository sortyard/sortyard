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
