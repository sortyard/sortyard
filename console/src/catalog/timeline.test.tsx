// The item's own screen (/console/items/<id>), with the timeline and the log a person reads.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";

afterEach(cleanup);

test("CASE 1-3: an item says in words what happens, who acts and the time left; its events are grouped by run; its log follows, stops, resumes and says when it is incomplete", async () => {
  const at = (minutes: number) => new Date(Date.now() + minutes * 60_000).toISOString();
  const run = (sequence: number, state: string, owner: string, from: number, to: number | null, more = {}) => ({
    sequence, state, state_kind: "work", owner, job: true, entered_at: at(from), left_at: to === null ? null : at(to), dispatch: sequence, attempt: 1, deadline: null, detail: {}, ...more,
  });
  const event = (sequence: number, name: string, to: string, facts = {}) => ({ id: `e${sequence}`, ts: at(-60 + sequence), transition: { name, from: null, to }, facts: { sequence, ...facts } });
  const runs = [
    run(1, "building", "executor", -90, -60),
    run(2, "checking", "ci-adapter", -60, -40, { job: false, detail: { pull: 12 } }),
    run(3, "fixing-checks", "executor", -40, -30),
    run(4, "decision", "decision-service", -30, -30, { state_kind: "decision", job: false }),
    // The run the request interrupted goes on: the kernel gives the stay the same dispatch.
    run(5, "fixing-checks", "executor", -30, null, { dispatch: 3, deadline: at(30.5) }),
  ];
  const escalation = { id: "e6", ts: at(-1), transition: { name: "escalation", from: "fixing-checks", to: "fixing-checks" }, facts: { person_must_answer: true } };
  const events = [
    { id: "e0", ts: at(-91), transition: { name: "admit", from: null, to: null }, facts: {} },
    event(1, "start", "building"),
    event(2, "outcome", "checking", { outcome: "built" }),
    event(3, "outcome", "fixing-checks", { outcome: "red" }),
    event(4, "request", "decision", { request: { answer: "change-spec" } }),
    event(5, "decision", "fixing-checks", { decision: { answer: "resume" } }),
    escalation,
  ];
  const item = {
    id: "SY-1", project_id: "p1", title: "Ship it", lane: "python", repository: "sortyard/sortyard", blocked_by: ["SY-0"], blocks: [],
    state: "fixing-checks", state_kind: "work", owner: "executor", question: { cause: "request", answers: [] },
  };
  // Every run closed within a second: what is recorded says which had a Job, not how or when it ended.
  const quick = [
    run(1, "designing", "designer", -10, -9.995, { job: false }),
    run(2, "running", "command-runner", -9.995, -9.99),
    run(3, "decision", "decision-service", -9.99, -9.99, { state_kind: "decision", job: false }),
    run(4, "running", "command-runner", -9.99, -9.985, { job: false }),
    run(5, "withdrawn", "", -9.985, null, { state_kind: "terminal", owner: null, job: false }),
  ];
  const line = (seq: number, text: string) => ({ seq, container: "agent", at: at(0), text });
  // What the running Job has written so far, and whether its end was lost.
  let written = [line(1, "first line")];
  let incomplete = false;
  vi.stubGlobal("fetch", vi.fn(async (u: string) => {
    const url = new URL(u, "http://console");
    const path = url.pathname.replace("/v1/workspaces/ws-1", "");
    if (path === "/v1/session") return Response.json({ workspace_id: "ws-1", role: "operator", project_id: null, expires_at: "x" });
    if (path === "/items/SY-1") return Response.json(item);
    if (path === "/items/SY-2") return Response.json({ ...item, id: "SY-2", state: "escalated", state_kind: "need", owner: "person", question: { cause: "stuck", answers: ["direct"] } });
    if (path === "/items/SY-3") return Response.json({ ...item, id: "SY-3", state: "withdrawn", state_kind: "terminal", owner: null, question: null });
    if (path === "/items/SY-3/runs") return Response.json({ items: quick });
    if (path === "/items/SY-3/log")
      return Response.json({ item_id: "SY-3", dispatch: 2, lines: url.searchParams.get("dispatch") === "2" ? [line(1, "the clone failed")] : [], next: 1, complete: true, incomplete: false });
    if (path === "/items/SY-1/runs" || path === "/items/SY-2/runs") return Response.json({ items: runs });
    if (path === "/items/SY-1/timeline" || path === "/items/SY-2/timeline")
      return Response.json({ items: events, definitions: { "state-table": { kind: "state-table", scope: "project", project_id: "p1", version: 3 } } });
    if (path === "/items/SY-1/log") {
      const lines = written.filter((l) => l.seq > Number(url.searchParams.get("after")));
      return Response.json({ item_id: "SY-1", dispatch: 3, lines, next: written.length, complete: false, incomplete });
    }
    return Response.json({}, { status: 404 });
  }));
  sessionStorage.setItem("sortyard.token", "sy_secret");
  const open = async (path: string) => {
    cleanup();
    history.replaceState(null, "", path);
    render(<App />);
    return within(await screen.findByRole("region", { name: "Item" }));
  };
  try {
    // CASE 1: a running item, then one that waits.
    let page = await open("/console/items/SY-1");
    expect(await page.findByRole("heading", { level: 1, name: "Ship it" })).toBeTruthy();
    const header = page.getByRole("heading", { level: 1 }).closest("header")!;
    expect(await within(header).findByText("30 min left")).toBeTruthy();
    expect(header.textContent).toContain("Fixing red checks");
    expect(header.textContent).toContain("Acts now: the executor");
    expect(within(header).getByRole("link", { name: "#12" }).getAttribute("href")).toBe("https://github.com/sortyard/sortyard/pull/12");
    expect(within(header).queryByRole("link", { name: "Answer" })).toBeNull();

    // CASE 2: one entry for each run, in order, with its events in words; no raw name anywhere.
    const timeline = await page.findByRole("list", { name: "Timeline" });
    const said = [...timeline.children].map((g) => [g.querySelector("h2")!.textContent, ...[...g.querySelectorAll("ol > li > span:last-child")].map((s) => s.textContent)]);
    expect(said).toEqual([
      ["Building", "The item was admitted.", "Its workflow started."],
      ["Checks running", "The change was built."],
      ["Fixing red checks", "The checks failed.", "A person asked: Change the spec.", "Decided: Go on.", "A person was asked."],
    ]);
    expect(page.getAllByText("Workflow: the project's version 3")).toHaveLength(1);
    expect(document.querySelector("main")!.textContent).not.toMatch(/fixing-checks|ci-adapter|decision-service|change-spec|escalation|outcome/);

    page = await open("/console/items/SY-2");
    expect(await page.findByText(/It waits on a person\. The fixer said it is stuck\./)).toBeTruthy();
    // Answer leads to this item's own question, with the answers it takes.
    fireEvent.click(page.getByRole("link", { name: "Answer" }));
    const question = within(await page.findByRole("region", { name: "Question" }));
    expect(question.getByText("The fixer said it is stuck.")).toBeTruthy();
    expect(question.getByRole("listitem").textContent).toBe("Give direction: say the direction");
    expect(page.getByRole("heading", { level: 1, name: "Ship it" })).toBeTruthy();

    // CASE 3: the log at its own address follows the running Job.
    page = await open("/console/items/SY-1/log");
    const log = await page.findByRole("log");
    expect(log.textContent).toContain("first line");
    // The address names the Job shown, so a reload shows the same one.
    expect(window.location.search).toBe("?job=3");
    let height = 1_000;
    Object.defineProperty(log, "scrollHeight", { get: () => height });
    Object.defineProperty(log, "clientHeight", { get: () => 200 });
    const grow = async (text: string) => {
      height += 1_000;
      written = [...written, line(written.length + 1, text)];
      await waitFor(() => expect(log.textContent).toContain(text), { timeout: 4_000 });
    };
    await grow("second line");
    expect(log.scrollTop).toBe(2_000);
    // A scroll up stops it, one line is enough: new lines leave the reader where they are.
    log.scrollTop = 1_780;
    fireEvent.scroll(log);
    await grow("third line");
    expect(log.scrollTop).toBe(1_780);
    expect(page.getByText(/not following/)).toBeTruthy();
    // One tap, and it follows again.
    fireEvent.click(page.getByRole("button", { name: "Jump to end" }));
    expect(log.scrollTop).toBe(3_000);
    await grow("fourth line");
    expect(log.scrollTop).toBe(4_000);
    expect(page.queryByText(/incomplete/)).toBeNull();
    await act(async () => void (incomplete = true));
    expect(await page.findByText(/The log is incomplete: its Job was gone/, {}, { timeout: 4_000 })).toBeTruthy();

    // Of runs closed at once, the one with a Job has its log here; those that ran none are not listed.
    page = await open("/console/items/SY-3/log");
    expect((await page.findByRole("log")).textContent).toContain("the clone failed");
    expect(page.getAllByRole("option").map((o) => o.textContent)).toEqual([expect.stringMatching(/^Run 2: /)]);
  } finally {
    vi.unstubAllGlobals();
    sessionStorage.clear();
    history.replaceState(null, "", "/");
  }
}, 30_000);
