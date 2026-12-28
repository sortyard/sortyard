// A person who opens the console with All projects chosen can press any menu entry and get somewhere.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "./App";
import ITEM from "../../src/sortyard/console/views/item.json";
import ITEM_DECISIONS from "../../src/sortyard/console/views/item-decisions.json";
import RUNS from "../../src/sortyard/console/views/runs.json";

// A view of one item beside its project's runs, as a workspace may save.
const ITEM_PROJECT = {
  id: "item-project",
  title: "Item in project",
  spec: {
    route: "/items/{item_id}/projects/{project_id}",
    a2ui: [
      { version: "1.0", createSurface: { surfaceId: "s", catalogId: "https://sortyard.ai/spec/console-catalog.schema.json" } },
      {
        version: "1.0",
        updateComponents: {
          surfaceId: "s",
          components: [
            { id: "root", component: "Column", children: ["title", "runs"] },
            { id: "title", component: "Heading", text: { "@path": "/item/title" }, level: 1 },
            {
              id: "runs",
              component: "Table",
              rows: { "@path": "/runs/items" },
              columns: [{ key: "item_id", header: "Item", kind: "link" }],
              route: "/items/{item_id}",
              linkFields: [{ name: "item_id", field: "item_id" }],
              empty: "No runs",
            },
          ],
        },
      },
    ],
    bindings: [
      { path: "/item", operation: "getItem", params: { item_id: "{item_id}" } },
      { path: "/runs", operation: "listRuns", params: { project_id: "{project_id}" } },
    ],
  },
};

const VIEWS = [ITEM, ITEM_DECISIONS, RUNS, ITEM_PROJECT].map((v) => ({ ...v, builtin: true, route: v.spec.route }));
const RUN = { id: "run-1", item_id: "item-of-p2", project_id: "p2", stage: "build", state: "running" };
// Only item-x exists: a read of any other item is a 404.
const ITEM_X: Record<string, unknown> = {
  "/items/item-x": { id: "item-x", project_id: "p2", title: "Ship the chain view", state: "fixing", owner: "executor", reason: "fix-in-progress", repository: "sortyard/sortyard", blocked_by: [], blocks: [] },
  "/items/item-x/runs": { items: [], next_cursor: null },
  "/items/item-x/findings": { item_id: "item-x", open: 0, rounds: [] },
  "/eval-runs?subject_ref=item-x": { items: [], next_cursor: null },
  "/decisions?task_id=item-x": {
    items: [{ id: "dec-1", state: "open", question: "Which engine for item-x?", task_id: "item-x", item_id: "item-x", about: "item-x" }],
    next_cursor: null,
  },
};

beforeEach(() => {
  sessionStorage.clear();
  sessionStorage.setItem("sortyard.token", "sy_secret");
  history.replaceState(null, "", "/console/");
  vi.stubGlobal("fetch", async (url: string) => {
    if (url === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", project_id: null, expires_at: "x" });
    const path = url.replace("/v1/workspaces/ws-1", "");
    if (path === "/views") return Response.json({ items: VIEWS });
    const view = VIEWS.find((v) => path === `/views/${v.id}`);
    if (view) return Response.json(view);
    if (path === "/item-projects") return Response.json({ items: ["p1", "p2"].map((project_id) => ({ project_id, counts: {} })) });
    if (Object.hasOwn(ITEM_X, path)) return Response.json(ITEM_X[path]);
    if (/[/=]p2\b/.test(path)) return Response.json({ items: [RUN], next_cursor: null });
    return new Response("{}", { status: 404 });
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  history.replaceState(null, "", "/");
});

const menu = () => screen.findByRole("navigation", { name: "Main" });

test("CASE 1: with All projects, Runs offers the projects; choosing one shows its runs and selects it at the top", async () => {
  render(<App />);
  const top = (await screen.findByLabelText("Project")) as HTMLSelectElement;
  expect(top.value).toBe("");
  fireEvent.click(await within(await menu()).findByRole("button", { name: "Runs" }));
  expect(await screen.findByText("Choose a project to see this.")).toBeTruthy();
  const page = within(screen.getByRole("main"));
  expect(page.getByRole("heading", { name: "Runs" })).toBeTruthy();
  expect(await page.findByRole("button", { name: "p1" })).toBeTruthy();
  fireEvent.click(page.getByRole("button", { name: "p2" }));
  expect((await page.findAllByRole("link", { name: "item-of-p2" })).length).toBeGreaterThan(0);
  expect(top.value).toBe("p2");
  expect(screen.queryByText("Choose a project to see this.")).toBeNull();
  expect(window.location.pathname).toBe("/console/v/runs/p2");
});

test("CASE 2: Item and Item decisions are not in the menu; an item's address still opens it", async () => {
  history.replaceState(null, "", "/console/items/item-x");
  render(<App />);
  const nav = within(await menu());
  await nav.findByRole("button", { name: "Runs" });
  expect(nav.queryByRole("button", { name: "Item" })).toBeNull();
  expect(nav.queryByRole("button", { name: "Item decisions" })).toBeNull();
  // The address shows the item itself.
  const page = within(screen.getByRole("main"));
  expect(await page.findByRole("heading", { name: "Ship the chain view" })).toBeTruthy();
  expect(page.getByText("item-x")).toBeTruthy();
  expect(page.getByText("Fixing findings")).toBeTruthy();
  // The item's decisions are reached from the item.
  fireEvent.click(page.getByRole("button", { name: "Item decisions" }));
  expect(await page.findByRole("heading", { name: "Decisions about this item" })).toBeTruthy();
  expect(await page.findByText("Which engine for item-x?")).toBeTruthy();
  expect(window.location.pathname).toBe("/console/v/item-decisions/item-x");
});

// A saved view that needs an item and a project: its address gives the item, the person the project.
test.each([
  ["a button on the page", "/console/v/item-project/item-x", () => fireEvent.click(within(screen.getByRole("main")).getByRole("button", { name: "p2" }))],
  ["the picker at the top", "/console/v/item-project/item-x", () => fireEvent.change(screen.getByLabelText("Project"), { target: { value: "p2" } })],
  ["a button, from a link's address", "/console/#/v/item-project/item-x", () => fireEvent.click(within(screen.getByRole("main")).getByRole("button", { name: "p2" }))],
])("CASE 1: choosing a project keeps the item the address names: %s", async (_how, address, choose) => {
  history.replaceState(null, "", address);
  render(<App />);
  const page = within(await screen.findByRole("main"));
  expect(await page.findByText("Choose a project to see this.")).toBeTruthy();
  await page.findByRole("button", { name: "p2" });
  choose();
  expect(await page.findByRole("heading", { name: "Ship the chain view" })).toBeTruthy();
  expect((await page.findAllByRole("link", { name: "item-of-p2" })).length).toBeGreaterThan(0);
  expect((screen.getByLabelText("Project") as HTMLSelectElement).value).toBe("p2");
  expect(window.location.pathname + window.location.hash).toBe("/console/v/item-project/item-x/p2");
});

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

test.each(["/console/v/runs/p2", "/console/#/v/runs/p2", "/console/v/runs/p2?state=open"])(
  "CASE 1: a session that ends on a project's page (%s) comes back to that page after sign-in, once",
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
    expect((await screen.findAllByRole("link", { name: "item-of-p2" })).length).toBeGreaterThan(0);
    // Once: the front page opened later is the front page.
    await comeBack();
    expect(address()).toBe("/console/");
  },
);

test("CASE 1: an address opened on purpose is not replaced by a remembered one", async () => {
  provider();
  load("/console/v/runs/p2", "none");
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

test.each(["https://elsewhere.test/console/v/runs/p2", "//elsewhere.test/console/", "/console/../v1/session", "/console/#/notify/nid-secret"])(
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
  load("/console/v/runs/p2", "live");
  await menu();
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  await sendSignIn();
  expect(screen.queryByRole("alert")).toBeNull();
  await comeBack();
  expect(address()).toBe("/console/");
});

// The shell stays usable while the sign-out is on its way: a view opened then writes its address.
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
  await waitFor(() => expect(address()).toBe("/console/v/runs/p2"));
};
type Answer = "confirmed" | "lost";
test.each<[string, Answer, () => Promise<void>, () => Promise<void>]>([
  ["the sign-out is confirmed", "confirmed", async () => {}, providerSignIn],
  ["the sign-out is confirmed, and Back pressed after it", "confirmed", back, providerSignIn],
  ["the sign-out is done but its answer is lost", "lost", async () => void fireEvent.click(await screen.findByRole("button", { name: "Retry" })), providerSignIn],
  ["a read is refused first", "confirmed", async () => {}, providerSignIn],
  ["a token is used to sign in", "confirmed", async () => {}, enterToken],
  ["a token is used to sign in after Back", "confirmed", back, enterToken],
])("CASE 3: a view opened while the sign-out is on its way is not come back to: %s", async (how, answer, then, signInAgain) => {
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
  load("/console/v/runs/p2", "live");
  const nav = within(await menu());
  await screen.findAllByRole("link", { name: "item-of-p2" });
  fireEvent.change(await screen.findByLabelText("Project"), { target: { value: "p2" } });
  fireEvent.click(nav.getByRole("button", { name: "Home" }));
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  const refused = how === "a read is refused first";
  if (refused) session = "none";
  fireEvent.click(await nav.findByRole("button", { name: "Runs" }));
  expect(address()).toBe("/console/v/runs/p2");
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
  load("/console/v/runs/p2", "live");
  const nav = within(await menu());
  await nav.findByRole("button", { name: "Runs" });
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
  load("/console/v/runs/p2", "live");
  await menu();
  fireEvent.click(screen.getByRole("button", { name: "Sign out" }));
  fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
  const nav = within(await menu());
  fireEvent.change(await screen.findByLabelText("Project"), { target: { value: "p2" } });
  const runs = await nav.findByRole("button", { name: "Runs" });
  session = "none";
  fireEvent.click(runs);
  expect((await screen.findByRole("alert")).textContent).toBe(ENDED);
  await sendSignIn();
  await comeBack();
  expect(address()).toBe("/console/v/runs/p2");
});
