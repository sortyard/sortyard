// The Board: the open items of every project, or of the one picked, in four columns; and the menu it is
// in. And the Inbox, where a person answers what waits for them.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { App } from "../App";
import stylesheet from "../index.css?inline";
import ITEM_FIXTURE from "./item-view.fixture.json";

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
    if (path === "/item-projects")
      return Response.json({ items: Object.entries(ITEMS).map(([project_id, items]) => ({ project_id, counts: Object.fromEntries(["queue", "work", "need", "decision", "terminal"].map((k) => [k, items.filter((i) => (i.state_kind ?? "queue") === k).length])) })) });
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
      s.querySelector("h2 > span")!.textContent,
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
async function openBoardOf(project: string) {
  openConsole("/console/board");
  const picker = await screen.findByLabelText("Project");
  await within(picker).findByRole("option", { name: project });
  fireEvent.change(picker, { target: { value: project } });
}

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

test("CASE 1-2: the menu is Home, Inbox, Board and Settings; the Board shows every project's work with none picked; an old view's address opens Home", async () => {
  openConsole("/console/");
  const menu = within(await screen.findByRole("navigation", { name: "Main" }));
  // The shipped styles, at jsdom's own width, a desktop's (shell.test.tsx has the phone's): a
  // button is found by role only where they display it.
  const style = document.createElement("style");
  style.textContent = stylesheet;
  document.head.append(style);
  try {
    expect(getComputedStyle(screen.getByRole("navigation", { name: "Main" })).flexDirection).toBe("column");
    expect(menu.getAllByRole("button").map((b) => b.textContent?.trim())).toEqual(["Home", "Inbox", "Board", "Settings"]);
  } finally {
    style.remove();
  }
  fireEvent.click(await boardEntry());
  await waitFor(() => expect(columns()).toEqual({ ...BOARD_P1, "In work": [...BOARD_P1["In work"], expect.stringMatching(/other · p2.*Other project's work/)] }));
  expect(window.location.pathname).toBe("/console/board");
  for (const old of ["board/p1", "v/board/p1", "v/board", "#/v/board/p1", "#/board/p1", "chains/p1", "decisions", "delivery/p1", "evals", "items/ask/decisions", "overview/p1", "pickup/p1", "projects/p1", "projects/p1/decisions", "requests/p1", "runs/p1", "throughput/p1", "views", "v/-/views", "v/runs/p1", "v/item/ask", "#/v/decisions"]) {
    cleanup();
    openConsole(`/console/${old}`);
    expect(await screen.findByRole("heading", { level: 1, name: "Home" }), old).toBeTruthy();
  }
});

test("CASE 3: a click on a card opens that item", async () => {
  await openBoardOf("p1");
  fireEvent.click(await screen.findByText("Answer the review"));
  await waitFor(() => expect(window.location.pathname).toBe("/console/items/esc"));
  // The item's own page, with its data: its title as the heading, its id, and no error.
  expect(await screen.findByRole("heading", { level: 1, name: "Answer the review" })).toBeTruthy();
  const page = within(screen.getByRole("region", { name: "Item" }));
  expect(page.getByText("esc")).toBeTruthy();
  expect(page.getByText("Waiting on a person")).toBeTruthy();
});

test("CASE 5: a project with no open work says so", async () => {
  await openBoardOf("idle");
  expect(await screen.findByText("No open work in this project")).toBeTruthy();
  expect(columns()).toEqual({});
});

test("a board with a list still loading, or one that failed, never says there is no open work; a failed list leaves the others' cards", async () => {
  hold = "work";
  await openBoardOf("p2");
  await waitFor(() => expect(itemReads.filter((u) => u.pathname.includes("/p2/")).length).toBeGreaterThanOrEqual(4));
  expect(await screen.findByText("Loading…")).toBeTruthy();
  expect(screen.queryByText(/No open work/)).toBeNull();
  cleanup();
  hold = undefined;
  refuse = "work";
  await openBoardOf("p2");
  expect((await screen.findByRole("alert")).textContent).toContain("Could not read all of the open work.");
  expect(screen.queryByText("Loading…")).toBeNull();
  expect(screen.queryByText(/No open work/)).toBeNull();
  cleanup();
  await openBoardOf("p1");
  // A person's item of kind `work` is in the list that failed; every other card is there.
  const read = { ...BOARD_P1, "Waiting on a person": BOARD_P1["Waiting on a person"].filter((_, i) => i !== 2), "In work": [] };
  await waitFor(() => expect(columns()).toEqual(read));
  expect(screen.getByRole("alert").textContent).toContain("Could not read all of the open work.");
  // Read again it is whole, and what a list answered stays when a later read of it fails.
  refuse = undefined;
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(columns()).toEqual(BOARD_P1));
  expect(screen.queryByRole("alert")).toBeNull();
  refuse = "work";
  const later = vi.spyOn(Date, "now").mockReturnValue(Date.now() + 11_000);
  await act(async () => void document.dispatchEvent(new Event("visibilitychange")));
  later.mockRestore();
  expect((await screen.findByRole("alert")).textContent).toContain("Could not read all of the open work. This was read");
  expect(columns()).toEqual(BOARD_P1);
});

// Two items wait on a person, in two projects; an escalated item counts under `need`, never `decision`.
const ASKS = {
  p1: { id: "small", title: "Rename the button", held_ids: ["next"], cause: "limit", answers: ["continue", "withdraw"] },
  p2: { id: "big", title: "Choose the queue", held_ids: ["a", "b", "c"], cause: "stuck", answers: ["direct", "restart", "wait"] },
};
test("CASE 1-4: the Inbox: a person opens the ask that holds up most, answers it and sees the answer arrive; a draft is theirs and survives; a moved item says so; who may not answer sees who can", async () => {
  const start = Date.now();
  const ago = (minutes: number) => new Date(start - minutes * 60_000).toISOString();
  const asked = ago(30);
  let who = { id: "ada", role: "operator" };
  let moved = false;
  let asksFail = false;
  // The stay "big" asks in, how many asks its project reports, and what its next read of them waits for.
  let stay = asked;
  let p2Asks = 1;
  let held: Promise<void> | undefined;
  let p2Reads = 0;
  let projectReads = 0;
  // What the response to an answer the API took waits for.
  let slow: Promise<void> | undefined;
  let quietReads = 0;
  let spent = false;
  let requests: object[] = [];
  const posted: unknown[] = [];
  const run = (sequence: number, state: string, owner: string, cause: string, entered_at: string, left_at: string | null, deadline: string | null) => ({
    ...ITEM_FIXTURE.listItemRuns.items[0], sequence, state, owner, cause, entered_at, left_at, deadline, dispatch: sequence, attempt: 1, detail: {},
  });
  vi.stubGlobal("fetch", vi.fn(async (u: string, init?: RequestInit) => {
    const path = new URL(u, "http://console").pathname.replace("/v1/workspaces/ws-1", "");
    // Break-glass sessions of one role binding, each issued for a "Sam": only the token differs.
    if (path === "/v1/session") return Response.json({ workspace_id: "ws-1", role: who.role, actor: { kind: "operator", id: "on-call" }, on_behalf_of: { kind: "human", id: "Sam" }, token_id: `tok-${who.id}`, project_id: null, expires_at: ago(-600) });
    if (path === "/item-projects" && ++projectReads)
      return Response.json({ items: [...Object.keys(ASKS).map((project_id) => ({ project_id, asks: project_id === "p2" ? p2Asks : 1, counts: { queue: 0, work: 0, need: 1, decision: 0, terminal: 0 } })), { project_id: "quiet", asks: 0, counts: { queue: 0, work: 3, need: 0, decision: 0, terminal: 0 } }] });
    if (path === "/projects/quiet/asks") quietReads++;
    const project = /^\/projects\/(p1|p2)\/asks$/.exec(path)?.[1] as keyof typeof ASKS | undefined;
    if (project) {
      if (asksFail) return Response.json({ detail: "no" }, { status: 500 });
      const { id, held_ids, ...ask } = ASKS[project];
      const open = { ...ask, item_id: id, held: held_ids.length, held_ids, state: "escalated", reason: "person-must-answer", entered_at: asked, stay_entered_at: asked, stop_cause: ask.cause, asked: ["operator"], blockers: [], deadline: ago(-90), acting: "person-must-answer" };
      if (id === "big") {
        p2Reads++;
        open.stay_entered_at = stay;
        await held;
      }
      if (id === "small" && spent) return Response.json({ asks: [{ ...open, state: "withdrawn", cause: "fix-rounds-spent", stop_cause: "fix-rounds-spent", answers: ["start-over"], acting: undefined }] });
      return Response.json({ asks: moved && id === "big" ? [] : [open] });
    }
    if (path === "/items/small/requests" && init?.method === "POST") {
      posted.push(JSON.parse(String(init.body)));
      return Response.json({ id: "req-2", item_id: "small", answer: "start-over", follow_up: "small-v2" }, { status: 202 });
    }
    if (path === "/items/small") return Response.json({ ...ITEM_FIXTURE.getItem, id: "small", project_id: "p1", title: ASKS.p1.title, state: "withdrawn", state_kind: "terminal", owner: null, entered_at: asked, stop: null, question: null, spec: { outcome: "Do it all." } });
    if (path === "/items/big/requests" && init?.method === "POST") {
      const body = JSON.parse(String(init.body));
      // As requestItemChange: only the stay the answer names tells a stale one from one for the
      // stay the item is in now, which would take it.
      if (body.stay_entered_at !== undefined && body.stay_entered_at !== (moved ? ago(1) : stay))
        return Response.json({ detail: "item 'big' has moved on since the question this answers", reason_code: "moved" }, { status: 409 });
      posted.push(body);
      moved = true;
      requests = [{ id: "req-1", answer: "direct", reason: "Use Postgres", by: { kind: "operator", id: "on-call" }, sent_at: ago(2), delivered: { at: ago(2), sequence: 3, to: "decision" }, picked_up: { at: ago(1), dispatch: 4 } }];
      await slow;
      return Response.json({ id: "req-1", item_id: "big", answer: "direct", reason: "Use Postgres" }, { status: 202 });
    }
    if (path === "/items/big/requests") return Response.json({ items: requests });
    if (path === "/items/big") {
      const now = moved ? { state: "building", state_kind: "work", owner: "executor", entered_at: ago(1), stop: null } : { state: "escalated", state_kind: "need", owner: "person", entered_at: stay, stop: { phase: "building", log: null, workflow: {}, fired: { cause: "outcome", outcome: "stuck" } } };
      return Response.json({ ...ITEM_FIXTURE.getItem, id: "big", project_id: "p2", title: ASKS.p2.title, question: { cause: "stuck", answers: ASKS.p2.answers }, ...now });
    }
    if (path === "/items/big/runs")
      return Response.json({ items: [run(1, "building", "executor", "outcome", ago(82), asked, ago(22)), run(2, "escalated", "person", "decision", stay, moved ? ago(2) : null, ago(-90)), ...(moved ? [run(3, "decision", "decision-service", "request", ago(2), ago(1), null)] : [])] });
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

  // It asks again: what was typed for the earlier stay stands where the form would be, until discarded.
  let later = 0;
  const realNow = Date.now;
  vi.spyOn(Date, "now").mockImplementation(() => realNow() + later);
  const refresh = () => {
    later += 11_000;
    fireEvent(document, new Event("visibilitychange"));
  };
  moved = false;
  stay = ago(0.5);
  refresh();
  await waitFor(() => expect(within(screen.getByRole("region", { name: "Answer" })).getByDisplayValue("Use NATS")).toBeTruthy());
  expect(screen.getByText("How should it go on?")).toBeTruthy();
  expect(screen.getByText("The item moved on while you were answering.")).toBeTruthy();
  expect(await button("Copy")).toBeTruthy();
  expect(screen.queryByRole("form", { name: "Answer" })).toBeNull();
  fireEvent.click(await button("Discard"));
  fireEvent.click(await button("Give direction"));
  expect(await field()).toBe("");
  expect(posted).toHaveLength(1);

  // A refresh of the asks that fails keeps the question and takes no answer until one succeeds.
  const send = () => screen.getByRole<HTMLButtonElement>("button", { name: "Send: Give direction" });
  asksFail = true;
  refresh();
  await button("Retry");
  fireEvent.change(await screen.findByLabelText("Say the direction"), { target: { value: "Use Kafka" } });
  expect(send().disabled).toBe(true);
  expect(screen.getByText("How should it go on?")).toBeTruthy();
  expect(screen.getByText("The fixer said it is stuck.")).toBeTruthy();
  expect(within(screen.getByRole("region", { name: "What stopped" })).getByText("52 min of 1 h")).toBeTruthy();
  expect(screen.getByText("1 finding is open.")).toBeTruthy();
  asksFail = false;
  fireEvent.click(await button("Retry"));
  expect(send().disabled).toBe(true);
  await waitFor(() => expect(send().disabled).toBe(false));
  const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 50)));
  let release = () => {};
  slow = new Promise((resolve) => (release = resolve));
  fireEvent.click(send());
  await waitFor(() => expect(posted[1]).toEqual({ answer: "direct", reason: "Use Kafka", stay_entered_at: stay }));
  // Its response is slow: the page is left, and the item asks again before it comes. What is typed
  // for the new stay by then is kept.
  fireEvent.click(screen.getByRole("button", { name: /^Inbox/ }));
  moved = false;
  stay = ago(0.25);
  fireEvent.click(await screen.findByRole("link", { name: /Choose the queue/ }));
  await waitFor(() => expect(within(screen.getByRole("region", { name: "Answer" })).getByDisplayValue("Use Kafka")).toBeTruthy());
  fireEvent.click(await button("Discard"));
  await type("Use Pulsar");
  release();
  await settle();
  load();
  expect(await field()).toBe("Use Pulsar");

  // A project reported with no ask is not read, though a read of it waits its turn and the page still
  // shows the item as asking; and an answer still under way brings no ask back.
  held = new Promise((resolve) => (release = resolve));
  p2Reads = 0;
  refresh();
  await waitFor(() => expect(p2Reads).toBe(1));
  projectReads = 0;
  refresh();
  await waitFor(() => expect(projectReads).toBe(1));
  await settle();
  p2Asks = 0;
  refresh();
  expect(await screen.findByText(/^Who can answer this could not be read/)).toBeTruthy();
  await settle();
  release();
  await settle();
  expect(screen.queryByRole("form", { name: "Answer" })).toBeNull();
  expect(p2Reads).toBe(1);
  // Retry asks what is reported of the project, and it is read once that is an ask.
  fireEvent.click(await button("Retry"));
  await settle();
  expect(p2Reads).toBe(1);
  p2Asks = 1;
  fireEvent.click(await button("Retry"));
  expect(await field()).toBe("Use Pulsar");

  // An item closed with its fix rounds spent has one button, which files it anew as changed there.
  spent = true;
  load("/console/inbox/small");
  let over = within(await screen.findByRole("form", { name: "Answer" }));
  expect(over.getAllByRole("button").map((b) => b.textContent)).toEqual(["Start over"]);
  expect(over.getByLabelText<HTMLTextAreaElement>("What the new item should do").value).toBe("Do it all.");
  fireEvent.click(over.getByRole("button", { name: "Start over" })); // one press, no edit
  await waitFor(() => expect(window.location.hash + window.location.pathname).toContain("small-v2"));
  expect(posted.at(-1)).toEqual({ answer: "start-over", reason: "Start over.", stay_entered_at: asked });
  load("/console/inbox/small");
  over = within(await screen.findByRole("form", { name: "Answer" }));
  fireEvent.change(over.getByLabelText("What the new item should do"), { target: { value: "Do less." } });
  fireEvent.click(over.getByRole("button", { name: "Start over" }));
  await waitFor(() => expect(window.location.hash + window.location.pathname).toContain("small-v2"));
  expect(posted.at(-1)).toEqual({ answer: "start-over", reason: "Start over.", outcome: "Do less.", stay_entered_at: asked });
  localStorage.clear();
}, 30_000);
