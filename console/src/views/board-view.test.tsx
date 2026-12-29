// The built-in Board (src/sortyard/console/views/board.json) in the console itself: a project's
// open items in four columns, opened from the navigation, the page's choice or the Overview. And the
// Inbox, where a person answers what waits for them.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import ITEM_FIXTURE from "./item-view.fixture.json";

const BUILT_IN = Object.values(
  import.meta.glob("../../../src/sortyard/console/views/*.json", { eager: true, import: "default" }) as Record<string, { id: string; title: string; spec: { route: string } }>,
).map((v) => ({ ...v, builtin: true, version: null, created_by: null, updated_at: null, route: v.spec.route }));

const HOUR = 3_600_000;
const item = (id: string, title: string, state: string | null, state_kind: string | null, owner: string | null, hours: number) => ({
  id, title, state, state_kind, owner, milestone_id: null, lane: "l", repository: "o/r",
  entered_at: state === null ? null : new Date(Date.now() - hours * HOUR - 60_000).toISOString(),
});
type Item = ReturnType<typeof item>;
const ITEMS: Record<string, Item[]> = {
  p1: [
    item("done", "Already merged", "merged", "terminal", null, 9),
    item("gone", "Taken back", "withdrawn", "terminal", null, 9),
    item("ask", "Pick a design", "decision", "decision", "decision-service", 2),
    item("esc", "Answer the review", "escalated", "need", "person", 3),
    // A person's in any state a table gives them, whatever its kind.
    item("approve", "Approve the build", "approving", "work", "person", 4),
    item("held", "Held for a person", "on-hold", "queue", "person", 6),
    item("build", "Being built", "building", "work", "executor", 1),
    item("ci", "Held by CI", "waiting-on-ci", "need", "need", 5),
    item("line", "Next in line", "admitted", "queue", "scheduler", 26),
    item("new", "Just filed", null, null, null, 0),
  ],
  p2: [item("other", "Other project's work", "building", "work", "executor", 1)],
  idle: [item("old", "Merged long ago", "merged", "terminal", null, 99)],
};
let refuse: string | undefined;
let hold: string | undefined;
let itemReads: URL[];

function serve() {
  vi.stubGlobal("fetch", vi.fn(async (u: string) => {
    const url = new URL(u, "http://console");
    const path = url.pathname.replace("/v1/workspaces/ws-1", "");
    if (path === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "viewer", subject: "s", scope: null });
    if (path === "/views") return Response.json({ items: BUILT_IN });
    if (path === "/item-projects")
      return Response.json({ items: Object.keys(ITEMS).map((project_id) => ({ project_id, counts: { queue: 0, work: 0, need: 0, decision: 0 } })) });
    const view = BUILT_IN.find((v) => path === `/views/${v.id}`);
    if (view) return Response.json(view);
    const project = /^\/projects\/([^/]+)\/items$/.exec(path)?.[1];
    if (project) {
      itemReads.push(url);
      const kind = url.searchParams.get("state_kind");
      if (kind && kind === hold) return new Promise<Response>(() => {});
      if (kind && kind === refuse) return Response.json({ detail: "no" }, { status: 500 });
      return Response.json({ items: ITEMS[project].filter((i) => kind === null || (i.state_kind ?? "queue") === kind), next_cursor: null });
    }
    const [, id, part] = /^\/items\/([^/]+)(\/[a-z]+)?$/.exec(path) ?? [];
    const opened = Object.values(ITEMS).flat().find((i) => i.id === id);
    if (opened && !part) return Response.json({ ...ITEM_FIXTURE.getItem, ...opened });
    if (opened && part === "/runs") return Response.json(ITEM_FIXTURE.listItemRuns);
    if (opened && part === "/findings") return Response.json(ITEM_FIXTURE.getItemFindings);
    if (path === "/eval-runs") return Response.json(ITEM_FIXTURE.listEvalRuns);
    return Response.json({ detail: "not served here" }, { status: 404 });
  }));
}
function openConsole(path: string) {
  history.replaceState(null, "", path);
  render(<App />);
}
const columns = () =>
  Object.fromEntries(
    [...document.querySelectorAll("section section")].map((s) => [
      s.querySelector("h4 > span")!.textContent,
      within(s as HTMLElement).queryAllByRole("link").map((a) => a.textContent),
    ]),
  );
const BOARD_P1 = {
  "Waiting on a person": [expect.stringMatching(/Pick a design.*decision.*2h 1m/), expect.stringMatching(/Answer the review.*escalated.*3h 1m/), expect.stringMatching(/Approve the build.*approving.*4h 1m/), expect.stringMatching(/Held for a person.*on-hold.*6h 1m/)],
  "In work": [expect.stringMatching(/Being built.*building.*1h 1m/)],
  "Waiting on something else": [expect.stringMatching(/Held by CI.*waiting-on-ci.*5h 1m/)],
  Queued: [expect.stringMatching(/Next in line.*admitted.*1d 2h/), expect.stringMatching(/Just filed/)],
};
const boardEntry = () => screen.findByRole("button", { name: "Board" });

beforeEach(() => {
  sessionStorage.setItem("sortyard.token", "sy_secret");
  refuse = hold = undefined;
  itemReads = [];
  serve();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  sessionStorage.clear();
  history.replaceState(null, "", "/");
});

test("CASE 1: with a project picked, the Board shows its open items in the four columns, and none that ended", async () => {
  openConsole("/console/");
  const picker = await screen.findByLabelText("Project");
  await within(picker).findByRole("option", { name: "p1" });
  fireEvent.change(picker, { target: { value: "p1" } });
  fireEvent.click(await boardEntry());
  await waitFor(() => expect(columns()).toEqual(BOARD_P1));
  expect(Object.keys(columns())).toEqual(Object.keys(BOARD_P1));
  expect(document.body.textContent).not.toMatch(/Already merged|Taken back|Other project/);
  // Only open work is read, never the whole history.
  expect(itemReads.map((u) => u.searchParams.get("state_kind")).sort()).toEqual(["decision", "need", "queue", "work"]);
});

test("CASE 2: with no project picked, the page asks for one, and choosing opens its board", async () => {
  openConsole("/console/");
  fireEvent.click(await boardEntry());
  expect(await screen.findByText("Choose a project to see this.")).toBeTruthy();
  fireEvent.click(await screen.findByRole("button", { name: "p1" }));
  await waitFor(() => expect(columns()).toEqual(BOARD_P1));
});

test("CASE 3: a click on a card opens that item", async () => {
  openConsole("/console/board/p1");
  fireEvent.click(await screen.findByText("Answer the review"));
  await waitFor(() => expect(window.location.hash).toBe("#/items/esc"));
  // The item's own page, with its data: its title as the heading, its id, and no error.
  expect(await screen.findByRole("heading", { level: 1, name: "Answer the review" })).toBeTruthy();
  const page = within(screen.getByRole("region", { name: "Item" }));
  expect(page.getByText("esc")).toBeTruthy();
  expect(page.getByText("Waiting on a person")).toBeTruthy();
});

test("CASE 4: a project name on the Overview opens its board", async () => {
  openConsole("/console/overview/p2");
  fireEvent.click(await screen.findByRole("link", { name: "p1" }));
  await waitFor(() => expect(columns()).toEqual(BOARD_P1));
});

test("CASE 5: a project with no open work says so", async () => {
  openConsole("/console/board/idle");
  expect(await screen.findByText("No open work in this project")).toBeTruthy();
  expect(columns()).toEqual({});
});

test("a board with a list still loading, or one that failed, never says there is no open work", async () => {
  hold = "work";
  openConsole("/console/board/idle");
  await waitFor(() => expect(itemReads).toHaveLength(4));
  expect(await screen.findByText("Loading…")).toBeTruthy();
  expect(screen.queryByText("No open work in this project")).toBeNull();
  cleanup();
  hold = undefined;
  refuse = "work";
  openConsole("/console/board/idle");
  expect((await screen.findByRole("alert")).textContent).toContain("/work (listItems)");
  await waitFor(() => expect(screen.queryByText("Loading…")).toBeNull());
  expect(screen.queryByText("No open work in this project")).toBeNull();
});

// Two items wait on a person, in two projects; an escalated item counts under `need`, never `decision`.
const ASKS = {
  p1: { id: "small", title: "Rename the button", held_ids: ["next"], cause: "limit", answers: ["continue", "withdraw"] },
  p2: { id: "big", title: "Choose the queue", held_ids: ["a", "b", "c"], cause: "stuck", answers: ["direct", "restart", "wait"] },
};
test("CASE 1-4: the Inbox: a person opens the ask that holds up most, answers it and sees the answer arrive; a draft is theirs and survives; a moved item says so; who may not answer sees who can", async () => {
  const start = Date.now();
  const ago = (minutes: number) => new Date(start - minutes * 60_000).toISOString();
  let asked = ago(30);
  let who = { id: "ada", role: "operator" };
  let moved = false;
  let asksFail = false;
  let expired = false;
  let quietReads = 0;
  let counts: Record<string, number> = { p1: 1, p2: 1, quiet: 0 };
  let held: (() => void)[] | null = null;
  let itemHeld: Promise<void> | null = null;
  let postHeld: Promise<void> | null = null;
  const heldReads: string[] = [];
  let requests: object[] = [];
  const posted: unknown[] = [];
  const run = (sequence: number, state: string, owner: string, cause: string, entered_at: string, left_at: string | null, deadline: string | null) => ({
    ...ITEM_FIXTURE.listItemRuns.items[0], sequence, state, owner, cause, entered_at, left_at, deadline, dispatch: sequence, attempt: 1, detail: {},
  });
  vi.stubGlobal("fetch", vi.fn(async (u: string, init?: RequestInit) => {
    const path = new URL(u, "http://console").pathname.replace("/v1/workspaces/ws-1", "");
    if (expired) return Response.json({ detail: "expired" }, { status: 401 });
    // Break-glass sessions of one role binding, each issued for a "Sam": only the token differs.
    if (path === "/v1/session") return Response.json({ workspace_id: "ws-1", role: who.role, actor: { kind: "operator", id: "on-call" }, on_behalf_of: { kind: "human", id: "Sam" }, token_id: `tok-${who.id}`, project_id: null, expires_at: ago(-600) });
    if (path === "/views") return Response.json({ items: BUILT_IN });
    if (path === "/item-projects")
      return Response.json({ items: Object.entries(counts).map(([project_id, asks]) => ({ project_id, asks, counts: { queue: 0, work: 3, need: asks, decision: 0, terminal: 0 } })) });
    if (held && path.endsWith("/asks")) {
      heldReads.push(path.split("/")[2]);
      await new Promise<void>((answer) => held!.push(answer));
    }
    if (path === "/projects/quiet/asks") quietReads++;
    const project = /^\/projects\/(p1|p2)\/asks$/.exec(path)?.[1] as keyof typeof ASKS | undefined;
    if (project) {
      if (asksFail) return Response.json({ detail: "no" }, { status: 500 });
      const { id, held_ids, ...ask } = ASKS[project];
      const open = { ...ask, item_id: id, held: held_ids.length, held_ids, state: "escalated", reason: "person-must-answer", entered_at: asked, stay_entered_at: asked, stop_cause: ask.cause, asked: ["operator"], blockers: [], deadline: ago(-90), acting: "person-must-answer" };
      return Response.json({ asks: moved && id === "big" ? [] : [open] });
    }
    if (path === "/items/big/requests" && init?.method === "POST") {
      await postHeld;
      const body = JSON.parse(String(init.body));
      // As requestItemChange: only the stay the answer names tells a stale one from one for the
      // stay the item is in now, which would take it.
      if (body.stay_entered_at !== undefined && body.stay_entered_at !== (moved ? ago(1) : asked))
        return Response.json({ detail: "item 'big' has moved on since the question this answers", reason_code: "moved" }, { status: 409 });
      posted.push(body);
      moved = true;
      requests = [{ id: "req-1", answer: "direct", reason: "Use Postgres", by: { kind: "operator", id: "on-call" }, sent_at: ago(2), delivered: { at: ago(2), sequence: 3, to: "decision" }, picked_up: { at: ago(1), dispatch: 4 } }];
      return Response.json({ id: "req-1", item_id: "big", answer: "direct", reason: "Use Postgres" }, { status: 202 });
    }
    if (path === "/items/big/requests") return Response.json({ items: requests });
    if (path === "/items/big") {
      await itemHeld;
      const now = moved ? { state: "building", state_kind: "work", owner: "executor", entered_at: ago(1), stop: null } : { state: "escalated", state_kind: "need", owner: "person", entered_at: asked, stop: { phase: "building", log: null, workflow: {}, fired: { cause: "outcome", outcome: "stuck" } } };
      return Response.json({ ...ITEM_FIXTURE.getItem, id: "big", project_id: "p2", title: ASKS.p2.title, question: { cause: "stuck", answers: ASKS.p2.answers }, ...now });
    }
    if (path === "/items/big/runs")
      return Response.json({ items: [run(1, "building", "executor", "outcome", ago(82), asked, ago(22)), run(2, "escalated", "person", "decision", asked, moved ? ago(2) : null, ago(-90)), ...(moved ? [run(3, "decision", "decision-service", "request", ago(2), ago(1), null)] : [])] });
    if (path === "/items/big/findings") return Response.json({ item_id: "big", open: 1, rounds: [{ round: 1, kind: "fix", sequence: 1, open: 1, findings: [{ index: 0, kind: "security", answer: "fixed" }, { index: 1, kind: "data-loss", answer: "disagree" }] }] });
    return Response.json({ detail: "not served here" }, { status: 404 });
  }));
  const load = (path = window.location.pathname) => {
    cleanup();
    openConsole(path);
  };
  const button = (name: string) => screen.findByRole("button", { name });
  const field = async () => (await screen.findByLabelText<HTMLTextAreaElement>("Say the direction")).value;
  const type = async (value: string) => {
    fireEvent.click(await button("Give direction"));
    fireEvent.change(await screen.findByLabelText("Say the direction"), { target: { value } });
  };

  // CASE 1.
  openConsole("/console/inbox");
  await waitFor(() => expect(within(screen.getByRole("list", { name: "Asks" })).getAllByRole("link").map((a) => a.textContent)).toEqual([
    expect.stringMatching(/Choose the queue.*The fixer said it is stuck\..*Holds up 3 items.*1 h (29|30) min left/),
    expect.stringMatching(/Rename the button.*It ran past its time limit\..*Holds up 1 item/),
  ]));
  expect(quietReads).toBe(0);
  // The address says which asks are shown, also after a tap on the tab that leads here.
  fireEvent.click(await button("Mine"));
  expect(window.location.search).toBe("?mine=no");
  fireEvent.click(screen.getByRole("button", { name: /^Inbox/ }));
  expect(window.location.search).toBe("");
  expect((await button("Mine")).getAttribute("aria-pressed")).toBe("true");
  fireEvent.click(screen.getByRole("link", { name: /Choose the queue/ }));
  const page = within(await screen.findByRole("article"));
  expect(page.getByText("How should it go on?")).toBeTruthy();
  expect(page.getByText("The fixer said it is stuck.")).toBeTruthy();
  expect((await page.findByRole("region", { name: "What stopped" })).textContent).toMatch(/Building.*Run1.*52 min of 1 h/);
  expect(await page.findByText("1 finding is open.")).toBeTruthy();
  expect(within(page.getByRole("list", { name: "Open findings" })).getAllByRole("listitem").map((f) => f.textContent)).toEqual(["Finding 2 of round 1, Data loss: the fixer disagrees with it"]);
  const form = within(await page.findByRole("form", { name: "Answer" }));
  expect(form.getAllByRole("button").map((b) => b.textContent)).toEqual(["Give direction", "Build again from the base", "Wait"]);

  // CASE 2.
  await type("Use Redis");
  load();
  expect(await field()).toBe("Use Redis");
  who = { id: "ben", role: "operator" };
  load();
  await button("Give direction");
  expect(screen.queryByDisplayValue("Use Redis")).toBeNull();
  who = { id: "ada", role: "operator" };
  load();
  await button("Give direction");
  expect(screen.queryByDisplayValue("Use Redis")).toBeNull();

  // CASE 4.
  who = { id: "vic", role: "viewer" };
  load();
  expect(await screen.findByText("An admin or member can answer.")).toBeTruthy();
  expect(screen.getByText("The fixer said it is stuck.")).toBeTruthy();
  expect(await screen.findByRole("region", { name: "What stopped" })).toBeTruthy();
  for (const name of ["Give direction", "Build again from the base", "Wait"]) expect(screen.queryByRole("button", { name })).toBeNull();

  // Nor is a button offered while who is asked cannot be read.
  who = { id: "ada", role: "operator" };
  asksFail = true;
  load();
  expect(await screen.findByText(/^Who can answer this could not be read/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Give direction" })).toBeNull();
  asksFail = false;
  fireEvent.click(await button("Retry"));

  // The answer is sent, delivered and picked up.
  await type("Use Postgres");
  fireEvent.click(await button("Send: Give direction"));
  expect(await screen.findByText(/^This was answered by you at /)).toBeTruthy();
  expect(posted).toEqual([{ answer: "direct", reason: "Use Postgres", stay_entered_at: asked }]);
  expect(screen.getByRole("region", { name: "The answer sent" }).textContent).toMatch(/Sent 2 min ago.*Delivered 2 min ago.*Picked up 1 min ago/);

  // CASE 3: somebody else answered meanwhile, and the item is in work again.
  moved = false;
  requests = [];
  load();
  await type("Use NATS");
  moved = true;
  fireEvent.click(await button("Send: Give direction"));
  expect(await screen.findByText("The item moved on while you were answering.")).toBeTruthy();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Give direction" })).toBeNull());
  expect(screen.getByDisplayValue("Use NATS")).toBeTruthy();
  expect(await button("Copy")).toBeTruthy();
  // The stay it is in now was sent nothing.
  expect(posted).toHaveLength(1);

  // The frame reads again when its page is shown after a while.
  let later = 0;
  const clock = Date.now.bind(Date);
  vi.spyOn(Date, "now").mockImplementation(() => clock() + later);
  const refresh = () => {
    later += 11_000;
    fireEvent(document, new Event("visibilitychange"));
  };

  // Who is asked cannot be read any more: the ask stays on the page, and nothing can be sent.
  moved = false;
  load();
  expect(await field()).toBe("Use NATS");
  const send = async () => (await button("Send: Give direction")) as HTMLButtonElement;
  await waitFor(async () => expect((await send()).disabled).toBe(false));
  asksFail = true;
  refresh();
  expect(await screen.findByText(/^Who can answer this could not be read/)).toBeTruthy();
  expect((await send()).disabled).toBe(true);
  expect(screen.getByText("The fixer said it is stuck.")).toBeTruthy();
  expect(screen.getByRole("region", { name: "What stopped" })).toBeTruthy();
  // Nor while it is read again: only its answer lets the person send.
  asksFail = false;
  held = [];
  fireEvent.click(await button("Retry"));
  await waitFor(() => expect(held).toHaveLength(1));
  expect((await send()).disabled).toBe(true);
  held.forEach((answer) => answer());
  held = null;
  await waitFor(async () => expect((await send()).disabled).toBe(false));

  // The item asks again, less than a millisecond later, and takes the same answers: what was typed
  // for the ask before is not offered for this one, and can still be copied.
  asked = asked.replace("Z", "999Z");
  refresh();
  expect((await screen.findByLabelText<HTMLTextAreaElement>("What you typed")).value).toBe("Use NATS");
  fireEvent.click(await button("Give direction"));
  expect(await field()).toBe("");
  expect((await send()).disabled).toBe(true);
  fireEvent.click(await button("Wait"));
  fireEvent.change(screen.getByLabelText("Add a note, if it helps"), { target: { value: "Until Monday" } });
  fireEvent.click(await button("Give direction"));
  fireEvent.change(screen.getByLabelText("Say the direction"), { target: { value: "Use Kafka" } });
  expect(screen.getByDisplayValue("Use NATS")).toBeTruthy();
  fireEvent.click(await send());
  expect(await screen.findByText(/^This was answered by you at /)).toBeTruthy();
  expect(posted[1]).toEqual({ answer: "direct", reason: "Use Kafka", stay_entered_at: asked });
  // Only what was sent is gone: the rest can still be copied, also after a reload, until discarded.
  const unsent = async () => (await screen.findByLabelText<HTMLTextAreaElement>("What you typed")).value;
  expect(await unsent()).toBe("Use NATS\n\nUntil Monday");
  load();
  expect(await unsent()).toBe("Use NATS\n\nUntil Monday");
  fireEvent.click(await button("Discard"));
  expect(screen.queryByLabelText("What you typed")).toBeNull();

  // Signing out takes what was typed with it: an answer that arrives after that, or after the same
  // person signed in again, puts nothing back, and no other tab ever had it.
  const inStorage = () => JSON.stringify([{ ...sessionStorage }, { ...localStorage }]);
  const askPage = window.location.pathname;
  const signIn = async () => {
    fireEvent.change(await screen.findByLabelText("API token"), { target: { value: "sy_secret" } });
    fireEvent.click(await button("Sign in"));
    await button("Sign out");
  };
  for (const signedInAgain of [false, true]) {
    moved = false;
    requests = [];
    sessionStorage.setItem("sortyard.token", "sy_secret");
    load(askPage);
    fireEvent.click(await button("Wait"));
    fireEvent.change(screen.getByLabelText("Add a note, if it helps"), { target: { value: "Ada's own note" } });
    await type("Use Pulsar");
    expect(JSON.stringify({ ...localStorage })).not.toContain("Ada's own note");
    let postAnswers = () => {};
    postHeld = new Promise((answer) => (postAnswers = answer));
    const before = posted.length;
    fireEvent.click(await send());
    fireEvent.click(await button("Sign out"));
    expect(inStorage()).not.toMatch(/Ada's own note|Use Pulsar/);
    if (signedInAgain) await signIn();
    postAnswers();
    await waitFor(() => expect(posted).toHaveLength(before + 1));
    await act(() => new Promise((r) => setTimeout(r, 50)));
    expect(inStorage()).not.toMatch(/Ada's own note|Use Pulsar/);
  }
  postHeld = null;

  // A session that expired keeps it for the same person in this tab.
  moved = false;
  requests = [];
  sessionStorage.setItem("sortyard.token", "sy_secret");
  load(askPage);
  await type("Use Kinesis");
  expired = true;
  refresh();
  await screen.findByLabelText("API token");
  expect(screen.queryByDisplayValue("Use Kinesis")).toBeNull();
  expired = false;
  await signIn();
  expect(await field()).toBe("Use Kinesis");

  // What the version before kept for every tab is found again by its person, not by another. While
  // the browser takes no write it stays there, and what is typed stays on the page, which says so.
  const old = JSON.stringify({ who: JSON.stringify(["ws-1", "token", "tok-ada"]), items: { big: { stay: asked, answer: "direct", texts: { direct: "Typed in an old console" } } } });
  sessionStorage.removeItem("sortyard.drafts");
  localStorage.setItem("sortyard.drafts", old);
  who = { id: "ben", role: "operator" };
  load(askPage);
  await button("Give direction");
  expect(screen.queryByDisplayValue("Typed in an old console")).toBeNull();
  expect(inStorage()).not.toContain("Typed in an old console");
  who = { id: "ada", role: "operator" };
  localStorage.setItem("sortyard.drafts", old);
  const setItem = Storage.prototype.setItem;
  const refuseDrafts = () =>
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
      if (key === "sortyard.drafts") throw new DOMException("full", "QuotaExceededError");
      setItem.call(this, key, value);
    });
  let refusing = refuseDrafts();
  load(askPage);
  await button("Give direction");
  expect(localStorage.getItem("sortyard.drafts")).toBe(old);
  refusing.mockRestore();
  load(askPage);
  expect(await field()).toBe("Typed in an old console");
  expect(localStorage.getItem("sortyard.drafts")).toBeNull();
  const retype = (value: string) => fireEvent.change(screen.getByLabelText("Say the direction"), { target: { value } });
  refusing = refuseDrafts();
  retype("Use Kinesis");
  expect(await field()).toBe("Use Kinesis");
  expect(screen.getByText(/Reloading this page would lose it/)).toBeTruthy();
  refusing.mockRestore();
  retype("Use Kinesis!");
  expect(screen.queryByText(/Reloading this page would lose it/)).toBeNull();

  // Signed in through the identity provider, the page stays until the API answers the sign-out, and
  // shows the text no more. Not confirmed, the person is still in and finds it again; once there is
  // no session any more it is gone.
  sessionStorage.removeItem("sortyard.token");
  load(askPage);
  expect(await field()).toBe("Use Kinesis!");
  fireEvent.click(await button("Sign out"));
  expect(screen.getByLabelText<HTMLTextAreaElement>("Say the direction").value).toBe("");
  fireEvent.click(await button("Retry"));
  await button("Sign out");
  history.replaceState(null, "", askPage);
  load(askPage);
  expect(await field()).toBe("Use Kinesis!");
  expired = true;
  fireEvent.click(await button("Sign out"));
  fireEvent.click(await button("Retry"));
  await screen.findByLabelText("API token");
  expect(inStorage()).not.toContain("Use Kinesis!");
  expired = false;
  history.replaceState(null, "", askPage);

  // The browser's Back shows a page as it was left, though somebody else signed in since.
  load(askPage);
  await type("Use Flink");
  who = { id: "ben", role: "operator" };
  fireEvent(window, Object.assign(new Event("pageshow"), { persisted: true }));
  expect(screen.queryByDisplayValue("Use Flink")).toBeNull();
  await button("Give direction");
  expect(screen.queryByDisplayValue("Use Flink")).toBeNull();
  expect(inStorage()).not.toContain("Use Flink");
  who = { id: "ada", role: "operator" };

  // The ask on the page closes, and its project is known to have none before the item is read
  // again: the project's asks are not read for it.
  moved = false;
  requests = [];
  load();
  await button("Give direction");
  let itemAnswers = () => {};
  itemHeld = new Promise((answer) => (itemAnswers = answer));
  counts = { p1: 1, p2: 0 };
  held = [];
  heldReads.length = 0;
  refresh();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Give direction" })).toBeNull());
  await act(() => new Promise((r) => setTimeout(r, 50)));
  moved = true;
  itemAnswers();
  expect(await screen.findByText(/^It is now: /)).toBeTruthy();
  expect(heldReads).toEqual(["p1"]);
  held.forEach((answer) => answer());
  heldReads.length = 0;
  itemHeld = null;

  // Every ask closes while the asks are being read: an answer from before brings none back, and a
  // project whose read still waited is not read.
  moved = false;
  counts = { p1: 1, p2: 1, a: 1, b: 1, last: 1 };
  held = [];
  load("/console/inbox");
  await waitFor(() => expect(heldReads).toEqual(["p1", "p2", "a", "b"]));
  counts = { p1: 0, p2: 0, a: 0, b: 0, last: 0 };
  refresh();
  expect(await screen.findByText("Nothing is waiting on a person.")).toBeTruthy();
  await act(async () => {
    held!.forEach((answer) => answer());
    await new Promise((r) => setTimeout(r, 50));
  });
  expect(screen.getByText("Nothing is waiting on a person.")).toBeTruthy();
  expect(heldReads).not.toContain("last");
  localStorage.clear();
}, 30_000);
