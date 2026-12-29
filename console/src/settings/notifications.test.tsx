import { StrictMode } from "react";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { resetRedemptions } from "./Notifications";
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
let prefsAnswer: (() => Promise<Response>) | null;
let views: unknown[];
let role: string;
let channels: { enabled: string[]; draining: string[] };
let listGate: Promise<void> | null;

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
  prefsAnswer = null;
  views = [];
  role = "operator"; // what getSession says of a member
  channels = { enabled: ["email", "slack", "telegram", "webpush"], draining: ["slack-old"] };
  listGate = null;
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
      return Response.json({ workspace_id: "ws-1", role, actor: { kind: "person", id: ME }, project_id: null, expires_at: "x" });
    if (url.endsWith("/item-projects")) return Response.json({ items: [] });
    if (url.endsWith("/provider-config")) return Response.json({ items: [] });
    if (url.endsWith("/views")) return Response.json({ items: views });
    if (url === `${WS}/channels` && method === "GET") return Response.json({ ...channels, webpush_vapid_public_key: VAPID });
    if (url === `${WS}/bindings` && method === "GET") {
      calls.push({ op: "listAddressBindings" });
      // The snapshot is taken when the request arrives, answered when the gate opens.
      const items = Object.values(bindings).map((b) => ({ ...b, link: undefined }));
      if (listGate) await listGate;
      return Response.json({ items });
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
    if (url === `${WS}/preferences/${ME}` && method === "GET")
      return prefsAnswer ? prefsAnswer() : Response.json({ principal_id: ME, ...prefs });
    if (url === `${WS}/preferences/${ME}` && method === "PUT") {
      calls.push({ op: "setNotifyPreferences", body });
      const on = new Set(channels.enabled.filter((c) => !channels.draining.includes(c)));
      if ([...body.escalation, ...body.decision].some((c: string) => !on.has(c))) return problem(422, "channel_not_enabled");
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
  resetRedemptions();
  seed();
  fakeApi();
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

// Opening a bind link changes nothing: the person confirms it.
const confirmLink = async () => fireEvent.click(await screen.findByRole("button", { name: "Confirm this address" }));

async function openNotifications() {
  // A person's cookie session: the page is not offered to an API token.
  sessionStorage.removeItem("sortyard.token");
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
  expect(screen.queryByText("Sign in to Sortyard")).toBeNull();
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

test("CASE 7: the route notify/<id> redeems the link once the person confirms, and shows the binding live", async () => {
  add({ id: "tg", channel: "telegram", state: "proven", address: "123" });
  links["n-1"] = "tg";
  history.replaceState(null, "", "/#/notify/n-1");
  render(<App />);
  await screen.findByRole("button", { name: "Confirm this address" });
  expect(ops()).toEqual([]);
  await confirmLink();
  await waitFor(() => expect(screen.getByTestId("state").textContent).toBe("live"));
  expect(ops()).toEqual(["redeemBindingLink"]);
  expect(calls[0]).toEqual({ op: "redeemBindingLink", id: "n-1" });
});

test("CASE 7b: a link answered 404 shows not-found and calls nothing else", async () => {
  history.replaceState(null, "", "/#/notify/n-gone");
  render(<App />);
  await confirmLink();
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
  // The first registration resolves before its worker is active; subscribing must wait for it.
  const worker = Object.assign(new EventTarget(), { state: "installing" });
  const reg = { active: null as unknown, installing: worker, waiting: null, pushManager: { subscribe } };
  subscribe.mockImplementation(async () => {
    if (!reg.active) throw new Error("no active worker");
    return { toJSON: () => ({ endpoint: "https://push.example.com/send/abc", keys: { p256dh: "P256", auth: "AUTH" } }) };
  });
  const register = vi.fn(async () => {
    setTimeout(() => {
      worker.state = "activated";
      reg.active = worker;
      worker.dispatchEvent(new Event("statechange"));
    }, 0);
    return reg;
  });
  Object.defineProperty(navigator, "serviceWorker", { value: { register }, configurable: true });
  try {
    await openNotifications();
    fireEvent.click(screen.getByRole("button", { name: "Bind Web Push" }));
    await row("b-1");
    expect(register).toHaveBeenCalledWith("/console/notify-sw.js", { scope: "/console/" });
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
  // Shown as revoked, without actions, outside the live list.
  const gone = screen.getByTestId("revoked-em");
  expect(gone.textContent).toContain("revoked");
  expect(within(gone).queryAllByRole("button")).toHaveLength(0);
  expect(calls.filter((c) => c.op === "removeAddressBinding")).toEqual([{ op: "removeAddressBinding", id: "em" }]);
});

test("the matrix is not writable until the stored choices load, and stays so when they cannot be read", async () => {
  let release!: () => void;
  prefs = { escalation: ["email"], decision: ["telegram"] };
  prefsAnswer = () => new Promise((r) => (release = () => r(Response.json({ principal_id: ME, ...prefs }))));
  await openNotifications();
  const matrix = screen.getByRole("region", { name: "Preferences" });
  const save = within(matrix).getByRole("button", { name: "Save preferences" }) as HTMLButtonElement;
  expect(save.disabled).toBe(true);
  expect((within(matrix).getAllByRole("checkbox") as HTMLInputElement[]).every((b) => b.disabled)).toBe(true);
  release();
  await waitFor(() => expect(save.disabled).toBe(false));
  expect((within(matrix).getByLabelText("Email for escalation") as HTMLInputElement).checked).toBe(true);
  fireEvent.click(within(matrix).getByLabelText("Slack for escalation"));
  fireEvent.click(save);
  await within(matrix).findByText("Saved.");
  expect(calls.filter((c) => c.op === "setNotifyPreferences")).toEqual([
    { op: "setNotifyPreferences", body: { escalation: ["email", "slack"], decision: ["telegram"] } },
  ]);
});

test("a failed read of the stored choices leaves the matrix read-only", async () => {
  prefsAnswer = async () => problem(503, "unavailable");
  await openNotifications();
  const matrix = screen.getByRole("region", { name: "Preferences" });
  expect((await within(matrix).findByRole("alert")).textContent).toContain("could not be read");
  expect((within(matrix).getByRole("button", { name: "Save preferences" }) as HTMLButtonElement).disabled).toBe(true);
  expect(calls.filter((c) => c.op === "setNotifyPreferences")).toEqual([]);
});

test("a stored opt-in for a drained channel is left out of the save", async () => {
  channels = { enabled: ["email", "slack", "telegram", "webpush"], draining: ["telegram"] };
  prefs = { escalation: ["telegram"], decision: [] };
  await openNotifications();
  const matrix = screen.getByRole("region", { name: "Preferences" });
  const save = within(matrix).getByRole("button", { name: "Save preferences" }) as HTMLButtonElement;
  await waitFor(() => expect(save.disabled).toBe(false));
  fireEvent.click(within(matrix).getByLabelText("Slack for decision"));
  fireEvent.click(save);
  await within(matrix).findByText("Saved.");
  expect(calls.filter((c) => c.op === "setNotifyPreferences")).toEqual([
    { op: "setNotifyPreferences", body: { escalation: [], decision: ["slack"] } },
  ]);
});

test("only the signed-in person's bindings are listed, for an owner too", async () => {
  role = "admin"; // what getSession says of an owner
  add({ id: "mine", channel: "email", state: "live", address: "me@example.com", acting_identity_id: "ai-1" });
  add({ id: "theirs", channel: "email", state: "live", address: "them@example.com", principal_id: "person-2" });
  await openNotifications();
  await row("mine");
  expect(screen.queryByTestId("binding-theirs")).toBeNull();
  expect(screen.queryByText("them@example.com")).toBeNull();
});

test("a binding confirmed elsewhere shows Accept when the person checks or returns", async () => {
  await openNotifications();
  fireEvent.click(screen.getByRole("button", { name: "Bind Telegram" }));
  const r = await row("b-1");
  Object.assign(bindings["b-1"], { state: "proven", address: "123", vendor_name: "Ada L" });
  fireEvent.click(screen.getByRole("button", { name: "Check confirmation" }));
  await waitFor(() => expect(within(r).getByTestId("state").textContent).toBe("proven"));
  expect(within(r).getByRole("button", { name: "Accept" })).toBeTruthy();
  Object.assign(bindings["b-1"], { state: "live", acting_identity_id: "ai-1" });
  fireEvent.focus(window);
  await waitFor(() => expect(within(r).getByTestId("state").textContent).toBe("live"));
});

test("a saved view routed at /notify/{id} does not take the bind link", async () => {
  views = [{ id: "v-1", name: "Notify", spec: { route: "/notify/{notification_id}" } }];
  add({ id: "tg", channel: "telegram", state: "proven", address: "123" });
  links["n-1"] = "tg";
  history.replaceState(null, "", "/#/notify/n-1");
  render(<App />);
  await confirmLink();
  await waitFor(() => expect(screen.getByTestId("state").textContent).toBe("live"));
  expect(ops()).toEqual(["redeemBindingLink"]);
});

test("the bind link is redeemed once under StrictMode", async () => {
  add({ id: "tg", channel: "telegram", state: "proven", address: "123" });
  links["n-1"] = "tg";
  history.replaceState(null, "", "/#/notify/n-1");
  render(
    <StrictMode>
      <App />
    </StrictMode>,
  );
  await confirmLink();
  await waitFor(() => expect(screen.getByTestId("state").textContent).toBe("live"));
  expect(ops()).toEqual(["redeemBindingLink"]);
});

test("a link redeemed in one sign-in is redeemed afresh after signing out and in again", async () => {
  add({ id: "tg", channel: "telegram", state: "proven", address: "123" });
  links["n-1"] = "tg";
  history.replaceState(null, "", "/#/notify/n-1");
  render(<App />);
  await confirmLink();
  await waitFor(() => expect(screen.getByTestId("state").textContent).toBe("live"));
  fireEvent.click(screen.getByText("Sign out"));
  await screen.findByText("Sign in to Sortyard");
  // The server has consumed the link: a later sign-in must hear that from it, not from the console.
  delete links["n-1"];
  history.replaceState(null, "", "/#/notify/n-1");
  fireEvent.change(await screen.findByLabelText("API token"), { target: { value: "sy_other" } });
  fireEvent.click(screen.getByText("Sign in"));
  await confirmLink();
  expect((await screen.findByRole("alert")).textContent).toContain("not found");
  expect(screen.queryByTestId("state")).toBeNull();
  expect(ops()).toEqual(["redeemBindingLink", "redeemBindingLink"]);
});

test("a re-read that was sent before a bind does not drop the new binding or its Telegram link", async () => {
  await openNotifications();
  let open!: () => void;
  listGate = new Promise((r) => (open = r));
  fireEvent.focus(window); // the re-read's snapshot holds no binding yet
  await waitFor(() => expect(calls.filter((c) => c.op === "listAddressBindings")).toHaveLength(2));
  listGate = null;
  fireEvent.click(screen.getByRole("button", { name: "Bind Telegram" }));
  const r = await row("b-1");
  expect(within(r).getByRole("link").getAttribute("href")).toBe(`https://t.me/${BOT}?start=n-b-1`);
  open();
  await waitFor(() => expect(calls.filter((c) => c.op === "listAddressBindings")).toHaveLength(3));
  await new Promise((r) => setTimeout(r, 20));
  const after = await row("b-1");
  expect(within(after).getByRole("link").getAttribute("href")).toBe(`https://t.me/${BOT}?start=n-b-1`);
  expect(within(after).getByTestId("state").textContent).toBe("pending");
});

test("a re-read that was sent before a remove does not bring the binding back live", async () => {
  add({ id: "e", channel: "email", state: "live", address: "me@example.com", acting_identity_id: "ai-1" });
  await openNotifications();
  const r = await row("e");
  let open!: () => void;
  listGate = new Promise((res) => (open = res));
  fireEvent.focus(window);
  await waitFor(() => expect(calls.filter((c) => c.op === "listAddressBindings")).toHaveLength(2));
  listGate = null;
  fireEvent.click(within(r).getByRole("button", { name: "Remove" }));
  await waitFor(() => expect(ops()).toEqual(["removeAddressBinding"]));
  open();
  await waitFor(() => expect(calls.filter((c) => c.op === "listAddressBindings")).toHaveLength(3));
  await new Promise((res) => setTimeout(res, 20));
  expect(screen.queryByTestId("binding-e")).toBeNull();
  expect(screen.getByTestId("revoked-e").textContent).toContain("revoked");
});
