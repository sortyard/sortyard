import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { resetProviders } from "./provider-store";
import { exactTime } from "../words";
import { timing } from "./subscriptions-api";

// A contract-level fake of the calls Settings › Subscriptions makes, as spec/openapi.json
// describes them: listSubscriptions, the Codex and Claude sign-in operations and
// removeCredential, and no other. It keeps a credential store whose values (tokens) never appear in any
// answer, as the API's never do, so the test can check none reaches the page.
const WS = "/v1/workspaces/ws-1";
const TOKEN = "sk-ant-oat01-NEVER-SHOWN";
const CODE = "claude-code-from-browser#state";
const ACCOUNT = "team@claude.example";
const forbidden = () =>
  Response.json({ type: "about:blank", title: "Forbidden", status: 403, detail: "admin only" }, { status: 403 });

type Cred = {
  name: string;
  updated_at: string | null;
  state: string;
  reason: string | null;
  signed_in_as: string | null;
  last_success: string | null;
  access_expires_at: string | null;
  capacity?: { state: string; until: string | null };
};
type Flow = Record<string, unknown> & { flow_id: string; provider: string; name: string; state: string };

let store: Record<string, { cred: Cred; value: string }>;
let flows: Record<string, Flow & { step: number; submitted?: boolean; account?: string }>;
let codexApproved: boolean;
let claudeStart: number;
let codes: string[];
// What a start is refused with, when it is.
let startRefusal: { status: number; reason_code: string; detail: string } | null;
// What submitting a code answers, when not the sign-in; the code may be taken all the same.
let submitRefusal: { status: number; reason_code: string; detail: string; taken: boolean } | null;
// Holds the answer to a call of `method` on a sign-in until `until` settles.
let hold: { method: string; until: Promise<void> } | null;

const inMinutes = (n: number) => new Date(Date.now() + n * 60_000).toISOString();

function seed() {
  store = {
    "byos/claude/old": {
      value: TOKEN,
      cred: {
        name: "old",
        updated_at: "2026-11-01T10:00:00Z",
        state: "refresh-failed",
        reason: "the refresh token was refused",
        signed_in_as: "team@example.com",
        last_success: "2026-11-20T08:00:00Z",
        access_expires_at: "2026-12-04T08:00:00Z",
      },
    },
  };
  flows = {};
  codexApproved = false;
  claudeStart = 0;
  codes = [];
  startRefusal = null;
  submitRefusal = null;
  hold = null;
}

function view(f: Flow & { step: number }): Flow {
  const { step: _step, submitted: _submitted, account: _account, ...rest } = f;
  return rest;
}

function listSubscriptions(admin: boolean) {
  const items = ["claude", "codex"].map((provider) => ({
    provider,
    kind: `byos/${provider}`,
    credentials: Object.entries(store)
      .filter(([slot]) => slot.startsWith(`byos/${provider}/`))
      .map(([, v]) => v.cred),
  }));
  const pending = Object.values(flows).filter((f) => f.state === "pending").map(view);
  return admin ? { items, pending_sign_ins: pending } : { items };
}

function signedIn(provider: string, name: string, who: string | null) {
  store[`byos/${provider}/${name}`] = {
    value: TOKEN,
    cred: {
      name,
      updated_at: "2026-12-03T12:00:00Z",
      state: "valid",
      reason: null,
      signed_in_as: who,
      last_success: "2026-12-03T12:00:00Z",
      access_expires_at: "2027-12-03T12:00:00Z",
    },
  };
}

// The Codex grant stays pending until codexApproved; the Claude sign-in goes a step on with each
// poll, as the API words them: its authorize URL on the third, and once it has the code, verified,
// stored and complete. Whose Claude account it is, it knows only from what came with the code.
const CLAUDE_BEFORE = ["preparing the sign-in", "starting the sign-in"];
const CLAUDE_AFTER = ["verifying the code with Claude", "storing the credential"];
function advance(f: Flow & { step: number }) {
  f.step += 1;
  if (f.provider === "codex" && codexApproved && f.state === "pending") {
    signedIn("codex", f.name, "dev@example.com");
    Object.assign(f, { state: "complete", reason: "signed in as dev@example.com" });
    delete f.user_code;
    delete f.verification_url;
    delete f.interval_seconds;
  }
  if (f.provider === "claude" && f.state === "pending") {
    const steps = f.submitted ? CLAUDE_AFTER : CLAUDE_BEFORE;
    if (f.step <= steps.length) f.reason = steps[f.step - 1];
    else if (f.submitted) {
      signedIn("claude", f.name, (f.account as string | undefined) ?? null);
      Object.assign(f, { state: "complete", reason: "signed in: the token is stored, valid for about a year" });
    } else
      Object.assign(f, {
        reason: "open the authorize link, sign in, and paste the code shown",
        authorize_url: "https://claude.ai/oauth/authorize?code=true&state=abc",
      });
  }
}

// The API's roles (spec/openapi.json): a workspace-wide admin or operator signs in, cancels and
// removes a subscription; anyone else (a viewer, a project-confined token) is refused.
function fakeApi(role: string, projectId: string | null = null) {
  const admin = (role === "admin" || role === "operator") && projectId === null;
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = (init?.headers as Record<string, string> | undefined)?.Authorization;
    if (auth !== "Bearer sy_secret") return new Response("{}", { status: 401 });
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role, project_id: projectId, expires_at: "x" });
    if (url.endsWith("/item-projects")) return Response.json({ items: [] });
    if (url.endsWith("/provider-config")) return Response.json({ items: [] });
    if (url === `${WS}/subscriptions` && method === "GET") return Response.json(listSubscriptions(admin));
    const start = url.match(/^\/v1\/workspaces\/ws-1\/credentials\/byos\/(claude|codex)\/sign-in$/);
    if (start && method === "POST") {
      if (!admin) return forbidden();
      if (startRefusal) return Response.json({ type: "about:blank", title: "Refused", ...startRefusal }, { status: startRefusal.status });
      expect(Object.keys(body)).toEqual(["name"]);
      expect(body.name).toMatch(/^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$/);
      const provider = start[1];
      const id = `${provider}-${Object.keys(flows).length + 1}`;
      const f: Flow & { step: number } = {
        flow_id: id,
        provider,
        name: body.name,
        state: "pending",
        reason: provider === "claude" ? "the sign-in is requested" : null,
        expires_at: inMinutes(15),
        step: 0,
      };
      if (provider === "codex")
        Object.assign(f, { user_code: "ABCD-1234", verification_url: "https://auth.openai.com/codex/device", interval_seconds: 5 });
      else claudeStart += 1;
      flows[id] = f;
      return Response.json(view(f), { status: 201 });
    }
    const one = url.match(/^\/v1\/workspaces\/ws-1\/credentials\/byos\/(claude|codex)\/sign-in\/([\w-]+)$/);
    if (one) {
      if (!admin) return forbidden();
      const f = flows[one[2]];
      if (!f) return new Response("{}", { status: 404 });
      if (hold && method === hold.method) await hold.until;
      if (method === "GET") {
        advance(f);
        return Response.json(view(f));
      }
      if (method === "POST") {
        expect(Object.keys(body)).toEqual(["code", "account"]);
        const refused = submitRefusal;
        if (!refused || refused.taken) {
          codes.push(body.code);
          Object.assign(f, { submitted: true, account: body.account, step: 0, reason: CLAUDE_AFTER[0] });
          delete f.authorize_url;
        }
        if (refused) return Response.json({ type: "about:blank", title: "Refused", ...refused }, { status: refused.status });
        return Response.json(view(f));
      }
      if (method === "DELETE") {
        Object.assign(f, { state: "failed", reason: "cancelled by op-admin" });
        delete f.authorize_url;
        delete f.user_code;
        return Response.json(view(f));
      }
    }
    const cred = url.match(/^\/v1\/workspaces\/ws-1\/credentials\/byos\/(claude|codex)\/([\w-]+)$/);
    if (cred && method === "DELETE") {
      if (!admin) return forbidden();
      delete store[`byos/${cred[1]}/${cred[2]}`];
      return new Response(null, { status: 204 });
    }
    return new Response("{}", { status: 404 });
  });
  vi.stubGlobal("fetch", fn);
  return fn;
}

const realPoll = timing.pollMs;
beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
  resetProviders();
  seed();
  timing.pollMs = () => 5;
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  timing.pollMs = realPoll;
});

async function openSubscriptions(byAddress = false) {
  if (byAddress) history.replaceState(null, "", "/console/settings/subscriptions");
  render(<App />);
  if (!byAddress) {
    fireEvent.click(await screen.findByRole("button", { name: "Settings" }));
    fireEvent.click(await screen.findByRole("button", { name: "Subscriptions" }));
  }
  return {
    claude: within(await screen.findByRole("region", { name: "Claude Code" })),
    codex: within(await screen.findByRole("region", { name: "Codex" })),
  };
}

// Everything the page holds: its text, every attribute and every field's value.
function pageText() {
  const parts = [document.body.textContent ?? ""];
  for (const el of Array.from(document.body.querySelectorAll("*"))) {
    for (const attr of Array.from(el.attributes)) parts.push(attr.value);
    if (el instanceof HTMLInputElement) parts.push(el.value);
  }
  return parts.join(" ");
}

test("Codex sign-in shows the user code and completes on poll; Claude sign-in submits the code; status shows keeper state", async () => {
  const fn = fakeApi("admin");
  const { claude, codex } = await openSubscriptions();

  // Keeper state: the Claude credential's refresh failed, with its reason and last refresh.
  const old = within(claude.getByRole("listitem", { name: "Claude Code old" }));
  expect(old.getByText("Not working: could not be refreshed")).toBeTruthy();
  expect(old.getByText("The refresh token was refused.")).toBeTruthy();
  expect(old.getByText("team@example.com")).toBeTruthy();
  expect(old.getByText(exactTime(new Date("2026-11-20T08:00:00Z")))).toBeTruthy();
  // Codex has none: missing.
  expect(codex.getByText("Not signed in")).toBeTruthy();

  // Codex: the user code, large and copyable, its link and a QR code; pending until approved.
  fireEvent.click(codex.getByRole("button", { name: "Sign in to Codex" }));
  expect((await codex.findByLabelText("User code")).textContent).toBe("ABCD-1234");
  expect(codex.getByRole("link", { name: "https://auth.openai.com/codex/device" })).toBeTruthy();
  expect(codex.getByRole("img", { name: "QR code of the sign-in link" })).toBeTruthy();
  await waitFor(() => expect(flows["codex-1"].step).toBeGreaterThan(1));
  expect(codex.getByLabelText("User code")).toBeTruthy();
  codexApproved = true;
  expect((await codex.findByRole("status")).textContent).toContain("Signed in as dev@example.com.");
  const signed = within(await codex.findByRole("listitem", { name: "Codex default" }));
  expect(signed.getByText("Working")).toBeTruthy();
  expect(signed.getByText("dev@example.com")).toBeTruthy();
  expect(codex.queryByLabelText("User code")).toBeNull();

  // Claude: "Sign in again" on a credential signs that one in, not `default`. The
  // authorize link and a field for the code; the code is sent once and cleared from the page,
  // and the sign-in completes on the next poll.
  fireEvent.click(old.getByRole("button", { name: "Sign in again" }));
  const link = await claude.findByRole("link", { name: "Claude's sign-in page" });
  expect(link.getAttribute("href")).toBe("https://claude.ai/oauth/authorize?code=true&state=abc");
  fireEvent.change(claude.getByLabelText("E-mail address of the Claude account"), { target: { value: ACCOUNT } });
  fireEvent.change(claude.getByLabelText("Code from Claude"), { target: { value: `  ${CODE} ` } });
  fireEvent.click(claude.getByRole("button", { name: "Submit code" }));
  expect(await claude.findByRole("status")).toBeTruthy();
  expect(codes).toEqual([CODE]);
  await waitFor(() =>
    expect(within(claude.getByRole("listitem", { name: "Claude Code old" })).getByText("Working")).toBeTruthy(),
  );
  expect(within(claude.getByRole("listitem", { name: "Claude Code old" })).getByText(ACCOUNT)).toBeTruthy();
  expect(claude.queryByRole("listitem", { name: "Claude Code default" })).toBeNull();
  expect(flows["claude-2"].name).toBe("old");
  const submit = fn.mock.calls.find(([u, init]) => init?.method === "POST" && String(u).endsWith("/sign-in/claude-2"));
  expect(JSON.parse(String(submit?.[1]?.body))).toEqual({ code: CODE, account: ACCOUNT });
  expect(pageText()).not.toContain(CODE);
  expect(pageText()).not.toContain(TOKEN);
});

test("a viewer sees status without actions and the page never renders a token", async () => {
  signedIn("codex", "default", "dev@example.com");
  const fn = fakeApi("viewer");
  const { claude, codex } = await openSubscriptions();
  expect(within(claude.getByRole("listitem", { name: "Claude Code old" })).getByText("Not working: could not be refreshed")).toBeTruthy();
  expect(within(codex.getByRole("listitem", { name: "Codex default" })).getByText("Working")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Sign in/ })).toBeNull();
  expect(screen.queryByRole("button", { name: /Remove/ })).toBeNull();
  expect(screen.getByText("Only an owner or admin signs a subscription in.")).toBeTruthy();
  expect(pageText()).not.toContain(TOKEN);
  // Only reads were made.
  expect(fn.mock.calls.every(([, init]) => (init?.method ?? "GET") === "GET")).toBe(true);
});

test("an operator with neither subscription signs both in, cancels each, and removes one", async () => {
  store = {};
  const fn = fakeApi("operator");
  const { claude, codex } = await openSubscriptions();
  expect(screen.queryByText(/Only an owner or admin/)).toBeNull();
  expect(claude.getByText("Not signed in")).toBeTruthy();
  expect(codex.getByText("Not signed in")).toBeTruthy();

  // Codex: the device code and its link, then cancelled from the page.
  fireEvent.click(codex.getByRole("button", { name: "Sign in to Codex" }));
  expect((await codex.findByLabelText("User code")).textContent).toBe("ABCD-1234");
  expect(codex.getByRole("link", { name: "https://auth.openai.com/codex/device" })).toBeTruthy();
  fireEvent.click(codex.getByRole("button", { name: "Cancel sign-in" }));
  expect((await codex.findByRole("alert")).textContent).toContain("Cancelled by op-admin.");
  expect(codex.getByRole("button", { name: "Sign in to Codex" })).toBeTruthy();

  // Claude: the authorize link and the code field, then cancelled from the page.
  fireEvent.click(claude.getByRole("button", { name: "Sign in to Claude Code" }));
  const link = await claude.findByRole("link", { name: "Claude's sign-in page" });
  expect(link.getAttribute("href")).toBe("https://claude.ai/oauth/authorize?code=true&state=abc");
  expect(claude.getByLabelText("Code from Claude")).toBeTruthy();
  fireEvent.click(claude.getByRole("button", { name: "Cancel sign-in" }));
  expect((await claude.findByRole("alert")).textContent).toContain("Cancelled by op-admin.");
  expect(Object.values(flows).every((f) => f.state === "failed")).toBe(true);

  // Signed in, the operator removes it after confirming.
  fireEvent.click(codex.getByRole("button", { name: "Sign in to Codex" }));
  await codex.findByLabelText("User code");
  codexApproved = true;
  const signed = within(await codex.findByRole("listitem", { name: "Codex default" }));
  fireEvent.click(signed.getByRole("button", { name: "Remove" }));
  fireEvent.click(signed.getByRole("button", { name: "Remove default" }));
  await waitFor(() => expect(store["byos/codex/default"]).toBeUndefined());
  expect(
    fn.mock.calls.some(([u, init]) => init?.method === "DELETE" && String(u) === `${WS}/credentials/byos/codex/default`),
  ).toBe(true);
});

test("a project-confined operator sees status without actions", async () => {
  fakeApi("operator", "proj-a");
  // The page is about the whole workspace, so Settings does not offer it; its address opens it.
  const { codex } = await openSubscriptions(true);
  expect(screen.queryByRole("button", { name: "Subscriptions" })).toBeNull();
  expect(codex.getByText("Not signed in")).toBeTruthy();
  expect(screen.queryByRole("button", { name: /Sign in/ })).toBeNull();
  expect(screen.getByText("Subscriptions are shared by the workspace.")).toBeTruthy();
});

test("a subscription out of capacity says until when, in the viewer's time; one with room does not", async () => {
  const until = new Date(Date.now() + 2 * 3600_000);
  signedIn("codex", "default", "dev@example.com");
  store["byos/claude/old"].cred.capacity = { state: "exhausted", until: until.toISOString() };
  store["byos/codex/default"].cred.capacity = { state: "ok", until: null };
  fakeApi("viewer");
  const { claude, codex } = await openSubscriptions();
  const row = claude.getByRole("listitem", { name: "Claude Code old" });
  expect(within(row).getByText(`Out until ${exactTime(until)}`)).toBeTruthy();
  expect(within(codex.getByRole("listitem", { name: "Codex default" })).queryByText(/^Out/)).toBeNull();
});

test("an admin removes a credential only after confirming it", async () => {
  const fn = fakeApi("admin");
  const { claude } = await openSubscriptions();
  const row = within(claude.getByRole("listitem", { name: "Claude Code old" }));
  fireEvent.click(row.getByRole("button", { name: "Remove" }));
  fireEvent.click(row.getByRole("button", { name: "Keep it" }));
  expect(fn.mock.calls.some(([, init]) => init?.method === "DELETE")).toBe(false);
  fireEvent.click(row.getByRole("button", { name: "Remove" }));
  fireEvent.click(row.getByRole("button", { name: "Remove old" }));
  expect((await claude.findByRole("status")).textContent).toBe("Removed old.");
  await waitFor(() => expect(claude.queryByRole("listitem", { name: "Claude Code old" })).toBeNull());
  expect(claude.getByText("Not signed in")).toBeTruthy();
  const del = fn.mock.calls.find(([, init]) => init?.method === "DELETE");
  expect(del?.[0]).toBe(`${WS}/credentials/byos/claude/old`);
});

test("a pending sign-in is picked up again, can be cancelled, and a refused start says why", async () => {
  flows["codex-9"] = {
    flow_id: "codex-9",
    provider: "codex",
    name: "default",
    state: "pending",
    reason: null,
    expires_at: inMinutes(15),
    user_code: "WXYZ-9876",
    verification_url: "https://auth.openai.com/codex/device",
    interval_seconds: 5,
    step: 0,
  };
  fakeApi("admin");
  const { claude, codex } = await openSubscriptions();
  expect((await codex.findByLabelText("User code")).textContent).toBe("WXYZ-9876");
  fireEvent.click(codex.getByRole("button", { name: "Cancel sign-in" }));
  expect((await codex.findByRole("alert")).textContent).toContain("Cancelled by op-admin.");
  expect(codex.getByRole("button", { name: "Sign in to Codex" })).toBeTruthy();

  startRefusal = { status: 503, reason_code: "sign_in_unavailable", detail: "Claude sign-in is not configured (kernel.signIn.image)" };
  fireEvent.click(within(claude.getByRole("listitem", { name: "Claude Code old" })).getByRole("button", { name: "Sign in again" }));
  expect((await claude.findByRole("alert")).textContent).toContain(
    "The sign-in did not start. Signing in to Claude Code is not set up on this installation.",
  );
  expect(claudeStart).toBe(0);
});

test("another subscription is added under the slug of the typed name, and a taken name is refused", async () => {
  fakeApi("admin");
  const { claude } = await openSubscriptions();
  fireEvent.click(claude.getByRole("button", { name: "Add a sign-in" }));
  const name = claude.getByLabelText("Name of the new sign-in");
  const signIn = () => claude.getByRole("button", { name: "Sign in" }) as HTMLButtonElement;
  fireEvent.change(name, { target: { value: "Old" } });
  expect(signIn().disabled).toBe(true);
  expect(claude.getByText("A sign-in named old already exists. Pick another name.")).toBeTruthy();
  expect(claude.getByText("Will be stored as: old")).toBeTruthy();
  fireEvent.change(name, { target: { value: "!!!" } });
  expect(signIn().disabled).toBe(true);
  expect(claude.getByText("That name has no letters or digits. Type a name with at least one.")).toBeTruthy();
  fireEvent.change(name, { target: { value: "Team_B" } });
  expect(signIn().disabled).toBe(false);
  expect(claude.getByText("Will be stored as: team-b")).toBeTruthy();
  fireEvent.click(signIn());
  expect(await claude.findByText("For the sign-in named team-b.", { exact: false })).toBeTruthy();
  expect(flows["claude-1"].name).toBe("team-b");
});

test("a late answer about a cancelled sign-in does not replace the newer one", async () => {
  const fn = fakeApi("admin");
  const { claude } = await openSubscriptions();
  const old = () => within(claude.getByRole("listitem", { name: "Claude Code old" }));
  fireEvent.click(old().getByRole("button", { name: "Sign in again" }));
  await claude.findByRole("link", { name: "Claude's sign-in page" });
  let release: () => void = () => {};
  hold = { method: "POST", until: new Promise<void>((r) => (release = r)) };
  fireEvent.change(claude.getByLabelText("E-mail address of the Claude account"), { target: { value: ACCOUNT } });
  fireEvent.change(claude.getByLabelText("Code from Claude"), { target: { value: CODE } });
  fireEvent.click(claude.getByRole("button", { name: "Submit code" }));
  await waitFor(() =>
    expect(fn.mock.calls.some(([u, init]) => init?.method === "POST" && String(u).endsWith("/sign-in/claude-1"))).toBe(true),
  );
  hold = null;
  fireEvent.click(claude.getByRole("button", { name: "Cancel sign-in" }));
  expect((await claude.findByRole("alert")).textContent).toContain("Cancelled by op-admin.");
  fireEvent.click(old().getByRole("button", { name: "Sign in again" }));
  expect(await claude.findByText("For the sign-in named old.", { exact: false })).toBeTruthy();
  await waitFor(() => expect(Object.keys(flows)).toEqual(["claude-1", "claude-2"]));
  release();
  // The submit's answer (about claude-1) arrives; the panel still follows claude-2.
  await new Promise((r) => setTimeout(r, 50));
  expect(claude.queryByRole("alert")).toBeNull();
  expect(claude.getByRole("button", { name: "Cancel sign-in" })).toBeTruthy();
  fireEvent.click(claude.getByRole("button", { name: "Cancel sign-in" }));
  await waitFor(() => expect(flows["claude-2"].state).toBe("failed"));
});

test("a sign-in the API no longer has ends, and Sign in comes back", async () => {
  flows["codex-9"] = {
    flow_id: "codex-9",
    provider: "codex",
    name: "default",
    state: "pending",
    reason: null,
    expires_at: inMinutes(15),
    user_code: "WXYZ-9876",
    verification_url: "https://auth.openai.com/codex/device",
    interval_seconds: 5,
    step: 0,
  };
  fakeApi("admin");
  const { codex } = await openSubscriptions();
  expect((await codex.findByLabelText("User code")).textContent).toBe("WXYZ-9876");
  delete flows["codex-9"]; // deleted an hour after it ended: the next poll is a 404
  expect((await codex.findByRole("alert")).textContent).toMatch(/no longer on record/);
  expect(codex.getByRole("button", { name: "Sign in to Codex" })).toBeTruthy();
});

test("a removed credential leaves the page even when the next read fails, which can be retried", async () => {
  const fn = fakeApi("admin");
  const real = fn.getMockImplementation()!;
  let failReads = false;
  fn.mockImplementation(async (url: string, init?: RequestInit) => {
    if (failReads && url === `${WS}/subscriptions`)
      return Response.json({ type: "about:blank", title: "Service Unavailable", status: 503, detail: "store down" }, { status: 503 });
    return real(url, init);
  });
  const { claude } = await openSubscriptions();
  const row = within(claude.getByRole("listitem", { name: "Claude Code old" }));
  failReads = true;
  fireEvent.click(row.getByRole("button", { name: "Remove" }));
  fireEvent.click(row.getByRole("button", { name: "Remove old" }));
  expect((await claude.findByRole("status")).textContent).toBe("Removed old.");
  expect(claude.queryByRole("listitem", { name: "Claude Code old" })).toBeNull();
  expect(await screen.findByText(/could not be read again. Store down\./)).toBeTruthy();
  failReads = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByText(/could not be read again/)).toBeNull());
  expect(claude.queryByRole("listitem", { name: "Claude Code old" })).toBeNull();
});

test("CASE 1-3: a broken sign-in says why and is signed in again, step by step, against the time that is left", async () => {
  // The page's own timers, wound on: the countdown and the poll are the ones a person gets.
  timing.pollMs = realPoll;
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const pass = (seconds: number) => act(() => vi.advanceTimersByTimeAsync(seconds * 1000));
  const fn = fakeApi("admin");
  let { claude, codex } = await openSubscriptions();
  const row = () => within(claude.getByRole("listitem", { name: "Claude Code old" }));
  const left = () => {
    const [, minutes, seconds] = claude.getByRole("timer").textContent!.match(/^(\d+):(\d\d) left$/)!;
    return Number(minutes) * 60 + Number(seconds);
  };

  // CASE 1: it does not work, why, and what to do about it.
  expect(row().getByText("Not working: could not be refreshed")).toBeTruthy();
  expect(row().getByText("The refresh token was refused.")).toBeTruthy();

  // CASE 3: the credential store does not answer, so nothing was changed.
  startRefusal = { status: 503, reason_code: "credential_store", detail: "connection refused" };
  fireEvent.click(row().getByRole("button", { name: "Sign in again" }));
  expect((await claude.findByRole("alert")).textContent).toContain("The credential store is not answering. Nothing was changed.");
  startRefusal = null;

  // CASE 2: every step in words of its own, one poll apart, and the time left running down.
  fireEvent.click(claude.getByRole("button", { name: "Start again" }));
  expect(await claude.findByText("Sign-in requested")).toBeTruthy();
  const atStart = left();
  expect(atStart).toBeGreaterThan(14 * 60);
  for (const step of ["Preparing the sign-in", "Starting the sign-in", "Waiting for your code"]) {
    await pass(2);
    expect(claude.getByText(step)).toBeTruthy();
  }
  expect(atStart - left()).toBeGreaterThanOrEqual(5);
  expect(atStart - left()).toBeLessThan(30);
  // Whose account it is can be told only on Claude's page: no code is taken without it.
  fireEvent.change(claude.getByLabelText("Code from Claude"), { target: { value: CODE } });
  expect((claude.getByRole("button", { name: "Submit code" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(claude.getByLabelText("E-mail address of the Claude account"), { target: { value: ACCOUNT } });
  const submit = () => {
    fireEvent.change(claude.getByLabelText("Code from Claude"), { target: { value: CODE } });
    fireEvent.click(claude.getByRole("button", { name: "Submit code" }));
  };
  // A code that was refused was not taken; one that got no answer may have been, and was.
  submitRefusal = { status: 503, reason_code: "credential_store", detail: "connection refused", taken: false };
  submit();
  expect(await claude.findByText("The code was not taken. The credential store is not answering. Nothing was changed.")).toBeTruthy();
  submitRefusal = { status: 503, reason_code: "outcome_unknown", detail: "timed out", taken: true };
  submit();
  expect(await claude.findByText(/It is not known whether the code was taken\./)).toBeTruthy();
  expect(claude.queryByText(/Nothing was changed/)).toBeNull();
  expect(claude.queryByLabelText("Code from Claude")).toBeNull();
  for (const step of ["Checking your code with Claude", "Saving the sign-in"]) {
    await pass(2);
    expect(claude.getByText(step)).toBeTruthy();
  }
  await pass(2);
  expect(row().getByText("Working")).toBeTruthy();
  // Whoever opens the page later, having seen none of it, reads whose account was signed in, and
  // that it is what was entered.
  cleanup();
  sessionStorage.removeItem("sortyard.sign-in.ws-1.claude");
  ({ claude, codex } = await openSubscriptions(true));
  expect(row().getByText(ACCOUNT)).toBeTruthy();
  expect(row().getByText("As entered at sign-in. Claude does not confirm it.")).toBeTruthy();

  // Two people sign Codex in under two names. The one asked for here is the one shown, now and
  // when the page is opened again, not the older one.
  const theirs = (id: string, name: string, user_code: string) => {
    const link = { verification_url: "https://auth.openai.com/codex/device", interval_seconds: 5 };
    const started_by = { kind: "operator", id: "jo" };
    flows[id] = { flow_id: id, provider: "codex", name, state: "pending", reason: null, expires_at: inMinutes(15), user_code, ...link, started_by, step: 0 };
  };
  theirs("codex-8", "older", "OLDR-0000");
  theirs("codex-9", "default", "MINE-1111");
  startRefusal = { status: 409, reason_code: "sign_in_pending", detail: "a Codex sign-in is pending" };
  fireEvent.click(codex.getByRole("button", { name: "Sign in to Codex" }));
  expect((await codex.findByRole("alert")).textContent).toBe("A sign-in for that name is already under way. jo started it.");
  expect(codex.getByLabelText("User code").textContent).toBe("MINE-1111");
  startRefusal = null;
  cleanup();
  ({ claude, codex } = await openSubscriptions(true));
  expect((await codex.findByLabelText("User code")).textContent).toBe("MINE-1111");

  // One listed when a new tab opens runs out while the page is away: opened again, it still says
  // so, and starts again although another name's sign-in is under way and shown.
  cleanup();
  sessionStorage.removeItem("sortyard.sign-in.ws-1.codex");
  delete flows["codex-8"];
  await openSubscriptions(true);
  await screen.findByLabelText("User code");
  cleanup();
  Object.assign(flows["codex-9"], { state: "expired", reason: "the 15-minute approval window passed without approval" });
  theirs("codex-8", "older", "OLDR-0000");
  ({ codex } = await openSubscriptions(true));
  expect((await codex.findByRole("alert")).textContent).toContain("It ran out of time before it was finished.");
  expect(codex.getByLabelText("User code").textContent).toBe("OLDR-0000");
  fireEvent.click(codex.getByRole("button", { name: "Start again" }));
  expect(await codex.findByText("For the sign-in named default.", { exact: false })).toBeTruthy();
  expect(codex.getByLabelText("User code").textContent).toBe("ABCD-1234");
  expect(flows["codex-8"].state).toBe("pending");
  // Of the credential operations, only those of this page were called.
  expect(fn.mock.calls.some(([u]) => u === `${WS}/credentials`)).toBe(false);
});
