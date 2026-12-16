import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { resetProviders } from "./provider-store";

// A contract-level fake of the Notify operations Settings › Notifications makes, as
// spec/openapi.json describes them: listNotifyChannels, listAddressBindings, startAddressBinding,
// acceptAddressBinding, removeAddressBinding, redeemBindingLink and the notify preferences.
const WS = "/v1/workspaces/ws-1/notify";
const ME = "person-1";
const VAPID = "BPublicVapidKey";
const BOT = "sortyard_bot";

type Binding = {
  id: string;
  principal_id: string;
  channel: string;
  address: string | null;
  state: string;
  vendor_name?: string | null;
  acting_identity_id?: string | null;
  started_at: string;
  expires_at?: string;
  link?: string;
};

let bindings: Record<string, Binding>;
let prefs: { escalation: string[]; decision: string[] };
let calls: { op: string; body?: unknown; id?: string }[];
let acceptAnswer: { status: number; reason?: string } | null;
let links: Record<string, string>;
let next: number;

const problem = (status: number, reason: string) =>
  Response.json({ type: "about:blank", title: reason, status, detail: reason, reason_code: reason }, {
    status,
    headers: { "Content-Type": "application/problem+json" },
  });

function seed() {
  bindings = {};
  prefs = { escalation: [], decision: [] };
  calls = [];
  acceptAnswer = null;
  links = {};
  next = 1;
}

function add(b: Partial<Binding> & { channel: string; state: string }): Binding {
  const id = b.id ?? `b-${next++}`;
  const full: Binding = { id, principal_id: ME, address: null, started_at: "2026-12-16T10:00:00Z", ...b };
  bindings[id] = full;
  return full;
}

function fakeApi() {
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (url === "/v1/session")
      return Response.json({ workspace_id: "ws-1", role: "member", actor: { kind: "person", id: ME }, project_id: null, expires_at: "x" });
    if (url.endsWith("/item-projects")) return Response.json({ items: [] });
    if (url.endsWith("/provider-config")) return Response.json({ items: [] });
    if (url.endsWith("/views")) return Response.json({ items: [] });
    if (url === `${WS}/channels` && method === "GET")
      return Response.json({ enabled: ["email", "slack", "telegram", "webpush"], draining: ["slack-old"], webpush_vapid_public_key: VAPID });
    if (url === `${WS}/bindings` && method === "GET") {
      calls.push({ op: "listAddressBindings" });
      return Response.json({ items: Object.values(bindings) });
    }
    if (url === `${WS}/bindings` && method === "POST") {
      calls.push({ op: "startAddressBinding", body });
      const b = add({ channel: body.channel, state: "pending", address: body.address ?? null, expires_at: "2026-12-16T10:15:00Z" });
      const answer = { ...b } as Binding;
      if (body.channel === "telegram") answer.link = `https://t.me/${BOT}?start=n-${b.id}`;
      return Response.json(answer, { status: 201 });
    }
    const accept = url.match(/^\/v1\/workspaces\/ws-1\/notify\/bindings\/([\w-]+)\/accept$/);
    if (accept && method === "POST") {
      calls.push({ op: "acceptAddressBinding", id: accept[1] });
      if (acceptAnswer) return problem(acceptAnswer.status, acceptAnswer.reason!);
      const b = bindings[accept[1]];
      Object.assign(b, { state: "live", acting_identity_id: "ai-1" });
      return Response.json(b);
    }
    const one = url.match(/^\/v1\/workspaces\/ws-1\/notify\/bindings\/([\w-]+)$/);
    if (one && method === "DELETE") {
      calls.push({ op: "removeAddressBinding", id: one[1] });
      Object.assign(bindings[one[1]], { state: "revoked" });
      return new Response(null, { status: 204 });
    }
    const redeem = url.match(/^\/v1\/workspaces\/ws-1\/notify\/links\/([\w-]+)\/redeem$/);
    if (redeem && method === "POST") {
      calls.push({ op: "redeemBindingLink", id: redeem[1] });
      const id = links[redeem[1]];
      if (!id) return problem(404, "not_found");
      Object.assign(bindings[id], { state: "live" });
      return Response.json(bindings[id]);
    }
    if (url === `${WS}/preferences/${ME}` && method === "GET") return Response.json({ principal_id: ME, ...prefs });
    if (url === `${WS}/preferences/${ME}` && method === "PUT") {
      calls.push({ op: "setNotifyPreferences", body });
      prefs = { escalation: body.escalation ?? [], decision: body.decision ?? [] };
      return Response.json({ principal_id: ME, ...prefs });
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
  history.replaceState(null, "", "/");
  resetProviders();
  seed();
  fakeApi();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

async function openNotifications() {
  render(<App />);
  fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
  fireEvent.click(await screen.findByRole("button", { name: "Notifications" }));
  return screen.findByRole("region", { name: "Bindings" });
}
const row = (id: string) => screen.findByTestId(`binding-${id}`);
const ops = () => calls.map((c) => c.op).filter((o) => o !== "listAddressBindings");

test("CASE 1: lists only the enabled channels; a draining one is out of service with no bind button", async () => {
  await openNotifications();
  const channels = screen.getByRole("region", { name: "Channels" });
  for (const c of ["Email", "Slack", "Telegram", "Web Push"])
    expect(within(channels).getByRole("button", { name: `Bind ${c}` })).toBeTruthy();
  const draining = within(channels).getByTestId("channel-slack-old");
  expect(draining.textContent).toContain("Out of service");
  expect(within(draining).queryByRole("button")).toBeNull();
  expect(within(channels).getAllByRole("button")).toHaveLength(4);
});

test("CASE 2: binding an email address starts a binding and shows it pending", async () => {
  await openNotifications();
  fireEvent.change(screen.getByLabelText("Email address"), { target: { value: "me@example.com" } });
  fireEvent.click(screen.getByRole("button", { name: "Bind Email" }));
  const r = await row("b-1");
  expect(calls.find((c) => c.op === "startAddressBinding")?.body).toEqual({ channel: "email", address: "me@example.com" });
  expect(within(r).getByTestId("state").textContent).toBe("pending");
  expect(r.textContent).toContain("A confirmation was sent to me@example.com");
});

test("CASE 3: binding Telegram shows the t.me deep link and the binding pending", async () => {
  await openNotifications();
  fireEvent.click(screen.getByRole("button", { name: "Bind Telegram" }));
  const r = await row("b-1");
  expect(calls.find((c) => c.op === "startAddressBinding")?.body).toEqual({ channel: "telegram" });
  const link = within(r).getByRole("link");
  expect(link.getAttribute("href")).toBe(`https://t.me/${BOT}?start=n-b-1`);
  expect(within(r).getByTestId("state").textContent).toBe("pending");
});

test("CASE 4: a proven Telegram binding shows the vendor id and name; Accept makes it live", async () => {
  add({ id: "tg", channel: "telegram", state: "proven", address: "123456789", vendor_name: "Ada L" });
  await openNotifications();
  const r = await row("tg");
  expect(r.textContent).toContain("123456789");
  expect(r.textContent).toContain("Ada L");
  fireEvent.click(within(r).getByRole("button", { name: "Accept" }));
  await waitFor(() => expect(within(r).getByTestId("state").textContent).toBe("live"));
  expect(calls.filter((c) => c.op === "acceptAddressBinding")).toEqual([{ op: "acceptAddressBinding", id: "tg" }]);
});

test("CASE 5a: Accept answered 403 step_up_unavailable says so and offers nothing else", async () => {
  add({ id: "sl", channel: "slack", state: "proven", address: "T1/U1", vendor_name: "ada" });
  acceptAnswer = { status: 403, reason: "step_up_unavailable" };
  await openNotifications();
  const r = await row("sl");
  fireEvent.click(within(r).getByRole("button", { name: "Accept" }));
  expect((await within(r).findByRole("alert")).textContent).toContain("no step-up configured");
  expect(within(r).queryAllByRole("button")).toHaveLength(0);
  expect(within(r).getByTestId("state").textContent).toBe("proven");
});

test("CASE 5b: Accept answered 401 step_up_required offers Sign in again, posting to /v1/auth/start", async () => {
  add({ id: "sl", channel: "slack", state: "proven", address: "T1/U1" });
  acceptAnswer = { status: 401, reason: "step_up_required" };
  await openNotifications();
  const r = await row("sl");
  fireEvent.click(within(r).getByRole("button", { name: "Accept" }));
  const again = await within(r).findByRole("button", { name: "Sign in again" });
  const form = again.closest("form")!;
  expect(form.getAttribute("method")).toBe("post");
  expect(form.getAttribute("action")).toBe("/v1/auth/start");
  // The session is kept, and the binding stays proven until accepted again.
  expect(sessionStorage.getItem("sortyard.token")).toBe("sy_secret");
  expect(within(r).getByTestId("state").textContent).toBe("proven");
  expect(screen.getByRole("region", { name: "Bindings" })).toBeTruthy();
});

test("CASE 6: a live binding with no acting identity is delivery-only; a failing one shows Remove", async () => {
  add({ id: "em", channel: "email", state: "live", address: "me@example.com", acting_identity_id: null });
  add({ id: "sl", channel: "slack", state: "failing", address: "T1/U1", acting_identity_id: "ai-2" });
  await openNotifications();
  const live = await row("em");
  expect(live.textContent).toContain("delivery-only");
  const failing = await row("sl");
  expect(within(failing).getByTestId("state").textContent).toBe("failing");
  expect(failing.textContent).not.toContain("delivery-only");
  expect(within(failing).getByRole("button", { name: "Remove" })).toBeTruthy();
});

test("CASE 7: the route notify/<id> redeems the link and shows the binding live", async () => {
  add({ id: "tg", channel: "telegram", state: "proven", address: "123" });
  links["n-1"] = "tg";
  history.replaceState(null, "", "/#/notify/n-1");
  render(<App />);
  await waitFor(() => expect(screen.getByTestId("state").textContent).toBe("live"));
  expect(ops()).toEqual(["redeemBindingLink"]);
  expect(calls[0]).toEqual({ op: "redeemBindingLink", id: "n-1" });
});

test("CASE 7b: a link answered 404 shows not-found and calls nothing else", async () => {
  history.replaceState(null, "", "/#/notify/n-gone");
  render(<App />);
  expect((await screen.findByRole("alert")).textContent).toContain("not found");
  expect(calls).toEqual([{ op: "redeemBindingLink", id: "n-gone" }]);
});

test("CASE 8: the preference matrix starts off; ticking Slack for escalation saves exactly that", async () => {
  await openNotifications();
  const matrix = screen.getByRole("region", { name: "Preferences" });
  const boxes = within(matrix).getAllByRole("checkbox") as HTMLInputElement[];
  expect(boxes).toHaveLength(8);
  expect(boxes.every((b) => !b.checked)).toBe(true);
  fireEvent.click(within(matrix).getByLabelText("Slack for escalation"));
  fireEvent.click(within(matrix).getByRole("button", { name: "Save preferences" }));
  await within(matrix).findByText("Saved.");
  expect(calls.filter((c) => c.op === "setNotifyPreferences")).toEqual([
    { op: "setNotifyPreferences", body: { escalation: ["slack"], decision: [] } },
  ]);
});

test("CASE 9: Web Push registers notify-sw.js, subscribes with the server key and sends the endpoint", async () => {
  const subscribe = vi.fn(async () => ({
    toJSON: () => ({ endpoint: "https://push.example.com/send/abc", keys: { p256dh: "P256", auth: "AUTH" } }),
  }));
  const register = vi.fn(async () => ({ pushManager: { subscribe } }));
  Object.defineProperty(navigator, "serviceWorker", { value: { register }, configurable: true });
  try {
    await openNotifications();
    fireEvent.click(screen.getByRole("button", { name: "Bind Web Push" }));
    await row("b-1");
    expect(register).toHaveBeenCalledWith("notify-sw.js");
    expect(subscribe).toHaveBeenCalledWith({ userVisibleOnly: true, applicationServerKey: VAPID });
    expect(calls.find((c) => c.op === "startAddressBinding")?.body).toEqual({
      channel: "webpush",
      address: "https://push.example.com/send/abc",
      material: { p256dh: "P256", auth: "AUTH" },
    });
  } finally {
    delete (navigator as unknown as Record<string, unknown>).serviceWorker;
  }
});

test("CASE 10: Remove revokes the binding and it leaves the live list", async () => {
  add({ id: "em", channel: "email", state: "live", address: "me@example.com", acting_identity_id: null });
  await openNotifications();
  const r = await row("em");
  fireEvent.click(within(r).getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(screen.queryByTestId("binding-em")).toBeNull());
  expect(calls.filter((c) => c.op === "removeAddressBinding")).toEqual([{ op: "removeAddressBinding", id: "em" }]);
});
