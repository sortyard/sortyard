// A person whose session ends comes back to the page they were on; one who signs out on purpose does not.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "./App";

// The project's one item in work, which its Board shows.
const ITEM = { id: "item-of-p2", title: "Item of p2", state: "building", state_kind: "work", owner: "executor", entered_at: "2026-12-20T14:02:00Z" };

beforeEach(() => {
  sessionStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
  history.replaceState(null, "", "/console/");
  vi.stubGlobal("fetch", async (url: string) => {
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", project_id: null, expires_at: "x" });
    const path = url.replace("/v1/workspaces/ws-1", "");
    if (path === "/item-projects") return Response.json({ items: ["p1", "p2"].map((project_id) => ({ project_id, counts: { work: project_id === "p2" ? 1 : 0 } })) });
    if (path.startsWith("/projects/p2/items?")) return Response.json({ items: path.includes("state_kind=work") ? [ITEM] : [], next_cursor: null });
    return new Response("{}", { status: 404 });
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

const menu = () => screen.findByRole("navigation", { name: "Main" });

// Signing in with the identity provider leaves the console and always comes back to /console/ (or
// there with a refusal): the page is loaded anew, with only the address and sessionStorage kept.
const ENDED = "You were signed out. Sign in and you will be back where you were.";
let session: "none" | "live" | "ending" = "none";
function provider() {
  sessionStorage.clear();
  const api = fetch;
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    if (url === "/v1/auth") return Response.json({ enabled: true, label: "Google" });
    if (url === "/v1/auth/sign-out") {
      session = "none";
      return new Response(null, { status: 204 });
    }
    if (session === "none") return new Response("{}", { status: 401 });
    // An ending session passes the startup check, and the page's own reads are refused.
    if (session === "ending") session = "none";
    return api(url, init);
  });
}
const address = () => window.location.pathname + window.location.search + window.location.hash;
function load(at: string, s: typeof session) {
  cleanup();
  session = s;
  history.replaceState(null, "", at);
  render(<App />);
}
const sendSignIn = async () =>
  fireEvent.submit((await screen.findByRole("button", { name: "Sign in with Google" })).closest("form")!);
async function comeBack() {
  load("/console/", "live");
  await menu();
}

test.each(["/console/board", "/console/#/board", "/console/board?state=open"])(
  "CASE 1: a session that ends on a page (%s) comes back to that page after sign-in, once",
  async (at) => {
    provider();
    load(at, "ending");
    expect((await screen.findByRole("alert")).textContent).toBe(ENDED);
    const place = address();
    await sendSignIn();
    // A refused sign-in lands on the front page; the next try still leads to the page.
    load("/console/?sign_in_error=expired", "none");
    await sendSignIn();
    await comeBack();
    expect(address()).toBe(place);
    expect((await screen.findAllByRole("link", { name: /item-of-p2/ })).length).toBeGreaterThan(0);
    // Once: the front page opened later is the front page.
    await comeBack();
    expect(address()).toBe("/console/");
  },
);

test("CASE 1: an address opened on purpose is not replaced by a remembered one", async () => {
  provider();
  load("/console/board", "none");
  await sendSignIn();
  load("/console/items/item-x", "live");
  await menu();
  expect(address()).toBe("/console/items/item-x");
  await comeBack();
  expect(address()).toBe("/console/");
});

test.each([
  ["an address outside the console", "/elsewhere#work", "/console/"],
  ["a bind link", "/console/workspaces/ws-1/notify/links#nid-secret", "/console/workspaces/ws-1/notify/links"],
  ["a notification's link", "/console/#/notify/nid-secret", "/console/"],
  ["a notification's path", "/console/notify/nid-secret", "/console/"],
  ["a link followed from a notification's path", "/console/notify/nid-secret#/overview", "/console/"],
])("CASE 2: %s is never stored or opened", async (_what, at, opens) => {
  provider();
  load(at, "none");
  await sendSignIn();
  const stored = JSON.stringify({ ...sessionStorage });
  expect(stored).not.toContain("nid-secret");
  expect(stored).not.toContain("elsewhere");
  await comeBack();
  expect(address()).toBe(opens);
});

test.each(["https://elsewhere.test/console/board", "//elsewhere.test/console/", "/console/../v1/session", "/console/#/notify/nid-secret"])(
  "CASE 2: a stored %s is not opened",
  async (stored) => {
    provider();
    sessionStorage.setItem("sortyard.place", stored);
    await comeBack();
    expect(address()).toBe("/console/");
  },
);

test("CASE 3: signing out on purpose, then in, opens the front page", async () => {
  provider();
  load("/console/board", "live");
  await menu();
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  await sendSignIn();
  expect(screen.queryByRole("alert")).toBeNull();
  await comeBack();
  expect(address()).toBe("/console/");
});

// The shell stays usable while the sign-out is on its way: a page opened then writes its address.
const enterToken = async () => {
  fireEvent.click(await screen.findByRole("button", { name: "Break-glass: sign in with an API token" }));
  fireEvent.change(screen.getByLabelText("API token"), { target: { value: "sy_secret" } });
  session = "live";
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
  await menu();
};
const providerSignIn = async () => {
  await sendSignIn();
  expect(sessionStorage.getItem("sortyard.place")).toBeNull();
  await comeBack();
};
const back = async () => {
  history.go(-2); // past Home, to the page open before it
  await waitFor(() => expect(address()).toBe("/console/board"));
};
type Answer = "confirmed" | "lost";
test.each<[string, Answer, () => Promise<void>, () => Promise<void>]>([
  ["the sign-out is confirmed", "confirmed", async () => {}, providerSignIn],
  ["the sign-out is confirmed, and Back pressed after it", "confirmed", back, providerSignIn],
  ["the sign-out is done but its answer is lost", "lost", async () => void fireEvent.click(await screen.findByRole("button", { name: "Retry" })), providerSignIn],
  ["a read is refused first", "confirmed", async () => {}, providerSignIn],
  ["a token is used to sign in", "confirmed", async () => {}, enterToken],
  ["a token is used to sign in after Back", "confirmed", back, enterToken],
])("CASE 3: a page opened while the sign-out is on its way is not come back to: %s", async (how, answer, then, signInAgain) => {
  provider();
  const api = fetch;
  let settle = () => {};
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    if (url !== "/v1/auth/sign-out") return api(url, init);
    await new Promise<void>((r) => (settle = r));
    const res = await api(url, init);
    if (answer === "lost") throw new TypeError("network");
    return res;
  });
  load("/console/board", "live");
  const nav = within(await menu());
  await screen.findAllByRole("link", { name: /item-of-p2/ });
  fireEvent.change(await screen.findByLabelText("Project"), { target: { value: "p2" } });
  fireEvent.click(nav.getByRole("button", { name: "Home" }));
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  const refused = how === "a read is refused first";
  if (refused) session = "none";
  fireEvent.click(await nav.findByRole("button", { name: "Board" }));
  expect(address()).toBe("/console/board");
  if (!refused) settle();
  if (answer === "lost") await screen.findByRole("button", { name: "Retry" });
  else await screen.findByRole("button", { name: "Sign in with Google" });
  expect(address()).toBe("/console/");
  await then();
  await screen.findByRole("button", { name: "Sign in with Google" });
  expect(screen.queryByRole("alert")).toBeNull();
  await signInAgain();
  expect(address()).toBe("/console/");
  settle();
});

test("CASE 3: a read refused while the sign-out is on its way does not say the session ended", async () => {
  provider();
  const api = fetch;
  let confirm = () => {};
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) => {
    const answer = await api(url, init);
    if (url === "/v1/auth/sign-out") await new Promise<void>((r) => (confirm = r));
    return answer;
  });
  load("/console/board", "live");
  const nav = within(await menu());
  await nav.findByRole("button", { name: "Board" });
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  fireEvent.click(nav.getByRole("button", { name: "Settings" })); // reads, refused
  await screen.findByRole("button", { name: "Sign in with Google" });
  expect(screen.queryByRole("alert")).toBeNull();
  // A token entered before the sign-out is answered is another session: the answer does not end it.
  await enterToken();
  confirm();
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByRole("button", { name: "Sign in with Google" })).toBeNull();
  await menu();
});

test("CASE 1: a sign-out that failed and left the session alive does not cost a later ended session its place", async () => {
  provider();
  const api = fetch;
  vi.stubGlobal("fetch", async (url: string, init?: RequestInit) =>
    url === "/v1/auth/sign-out" ? new Response("{}", { status: 503 }) : api(url, init),
  );
  load("/console/board", "live");
  await menu();
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
  const nav = within(await menu());
  fireEvent.change(await screen.findByLabelText("Project"), { target: { value: "p2" } });
  const board = await nav.findByRole("button", { name: "Board" });
  session = "none";
  fireEvent.click(board);
  expect((await screen.findByRole("alert")).textContent).toBe(ENDED);
  await sendSignIn();
  await comeBack();
  expect(address()).toBe("/console/board");
});
