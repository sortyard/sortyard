// Timeline (DESIGN §6.0): entries in order with status, duration and fields; each expands to a
// Code Block body; an absent value is its own "not recorded" state. Last, the item's own screen,
// which has the timeline a person reads.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { App } from "../App";
import { CATALOG_ID } from "./registry";
import { Surfaces } from "./Surfaces";

afterEach(cleanup);

function show(entries: unknown[]) {
  const V = "1.0";
  return render(
    <Surfaces
      messages={[
        { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
        { version: V, updateComponents: { surfaceId: "s", components: [{ id: "root", component: "Timeline", entries }] } },
      ]}
    />,
  );
}

const entriesOf = (c: HTMLElement) => Array.from(c.querySelectorAll<HTMLElement>("[data-slot=trace] > *"));
const titles = (c: HTMLElement) => entriesOf(c).map((e) => e.querySelector("[data-slot=trace-title]")?.textContent);
const open = (e: HTMLElement) => fireEvent.click(e.querySelector("[data-slot=trace-collapsible-trigger]")!);

test("entries render in order with status, duration and fields, the fields visible while collapsed", () => {
  const { container } = show([
    { title: "first", status: "done", started_at: "2026-01-01T00:00:00Z", ended_at: "2026-01-01T00:01:05Z", fields: [{ label: "cost", value: "$1" }], body: "log" },
    { title: "second", status: "running", started_at: "2026-01-01T00:02:00Z" },
    { title: "third", status: "error" },
    { title: "fourth", status: "pending" },
  ]);
  expect(titles(container)).toEqual(["first", "second", "third", "fourth"]);
  const [first, second, third, fourth] = entriesOf(container);
  const line = (e: HTMLElement) => e.querySelector("[data-slot=trace-line]")!.textContent!;
  expect(line(first)).toContain("done");
  expect(line(first)).toContain("1m 05s");
  expect(line(second)).toContain("running");
  expect(line(third)).toContain("error");
  expect(line(fourth)).toContain("pending");
  // Collapsed: the body is not shown, the fields are.
  expect(first.querySelector<HTMLElement>("[data-slot=trace-collapsible-content]")!.hidden).toBe(true);
  expect(first.querySelector("[data-slot=trace-collapsible-content]")!.contains(first.querySelector("[data-slot=trace-collapsible-content] [data-slot=code-block]"))).toBe(true);
  const hiddenPart = first.querySelector("[data-slot=trace-collapsible-content]")!;
  expect(hiddenPart.textContent).toBe("log");
  // The fields and times sit outside the collapsed part.
  expect(hiddenPart.textContent).not.toContain("cost");
  expect(first.textContent).toContain("cost");
  expect(first.textContent).toContain("$1");
});

test("a line expands to a Code Block body, JSON re-indented as recorded, as plain text", () => {
  const { container } = show([
    { title: "log", status: "done", body: "<b>line</b>\nsecond" },
    { title: "detail", status: "done", body: '{"a":1,"b":[2],"c":{},"d":[]}' },
    { title: "big", status: "done", body: '{"n":9007199254740993,"s":"\\u00e9 \\" ,"}' },
  ]);
  const [log, detail, big] = entriesOf(container);
  for (const e of [log, detail, big]) {
    open(e);
    expect(e.querySelector<HTMLElement>("[data-slot=trace-collapsible-content]")!.hidden).toBe(false);
  }
  const code = (e: HTMLElement) => e.querySelector("[data-slot=code-block][data-size=sm] pre code")!;
  expect(code(log).textContent).toBe("<b>line</b>\nsecond");
  expect(log.querySelector("b")).toBeNull();
  expect(code(detail).textContent).toBe(JSON.stringify({ a: 1, b: [2], c: {}, d: [] }, null, 2));
  expect(code(big).textContent).toBe('{\n  "n": 9007199254740993,\n  "s": "\\u00e9 \\" ,"\n}');
});

test("absent values show as not recorded, never as a failure", () => {
  const { container } = show([{ title: "gap", status: "absent", fields: [{ label: "PR" }, { label: "cost", value: "" }] }]);
  const [e] = entriesOf(container);
  expect(e.querySelector("[data-slot=trace-line]")!.textContent).toContain("not recorded");
  const text = e.textContent!;
  // status, started, ended, two fields, body
  expect(text.match(/not recorded/g)!.length).toBe(6);
  expect(text).not.toMatch(/error|failed/i);
});

test("a field value or url links only when it is an http/https url; anything else is inert text", () => {
  const { container } = show([
    {
      title: "t",
      status: "done",
      fields: [
        { label: "PR", url: "https://example.com/1" },
        { label: "bad", url: "javascript:alert(1)" },
        { label: "run", value: "https://example.com/run/2" },
        { label: "worse", value: "javascript:alert(2)" },
        { label: "note", value: "plain words" },
      ],
    },
  ]);
  const links = [...container.querySelectorAll("a")].map((a) => a.getAttribute("href"));
  expect(links).toEqual(["https://example.com/1", "https://example.com/run/2"]);
  expect(container.textContent).toContain("javascript:alert(1)");
  expect(container.textContent).toContain("javascript:alert(2)");
  expect(container.textContent).toContain("plain words");
});

test("a long unbroken field label and value can wrap instead of overflowing", () => {
  const { container } = show([{ title: "t", status: "done", fields: [{ label: "l".repeat(300), value: "x".repeat(300) }] }]);
  const dt = container.querySelector("dt")!;
  const dd = container.querySelector("dd")!;
  expect(dd.className).toContain("min-w-0");
  expect(dd.className).toContain("[overflow-wrap:anywhere]");
  expect(dd.parentElement!.className).toContain("min-w-0");
  // The label breaks anywhere and is capped, so it cannot push the value out of the timeline.
  expect(dt.className).toContain("min-w-0");
  expect(dt.className).toContain("[overflow-wrap:anywhere]");
  expect(dt.className).toMatch(/max-w-\[\d+%\]/);
});

const HOSTILE = [
  "<script>alert(1)</script>",
  "<img src=x onerror=alert(1)>",
  "<!channel>",
  "@here",
  "[x](javascript:alert(1))",
  "javascript:alert(1)",
  "**bold**",
  "`code`",
];

test.each(HOSTILE)("an expanded JSON body with hostile text is formatted as plain text: %s", (h) => {
  const render1 = (s: string) => {
    const r = show([{ title: "j", status: "done", body: JSON.stringify({ [s]: s, list: [s, { k: s }] }) }]);
    const [e] = entriesOf(r.container);
    open(e);
    return { container: r.container, e };
  };
  const shape = (c: Element) => Array.from(c.querySelectorAll("*")).map((el) => `${el.tagName}:${el.getAttributeNames().sort().join(",")}`);
  const baseline = render1("ok");
  const baseShape = shape(baseline.container);
  cleanup();
  const { container, e } = render1(h);
  // Formatted: the visible text is the re-indented JSON, hostile strings and all.
  const code = e.querySelector("[data-slot=code-block][data-size=sm] pre code")!;
  expect(code.textContent).toBe(JSON.stringify({ [h]: h, list: [h, { k: h }] }, null, 2));
  // No elements, attributes or links come from the body.
  expect(shape(container)).toEqual(baseShape);
  expect(container.querySelector("a, script, img, b, strong, em")).toBeNull();
  for (const el of Array.from(container.querySelectorAll("*"))) {
    for (const attr of Array.from(el.attributes)) expect(attr.value.includes(h)).toBe(false);
  }
});

test("the duration is not faded and a pending line is not dimmed", () => {
  const { container } = show([{ title: "p", status: "pending", started_at: "2026-01-01T00:00:00Z", ended_at: "2026-01-01T00:01:00Z" }]);
  const d = container.querySelector("[data-slot=trace-description]")!;
  expect(d.className).not.toMatch(/\/\d+|opacity/);
  expect(container.querySelector("[data-slot=trace-line]")!.className).not.toContain("opacity");
});

test("a null value is not recorded and does not hide the timeline", () => {
  const { container } = show([
    { title: "ok", status: "done", fields: [{ label: "cost", value: "$1" }] },
    { title: "gap", status: "done", started_at: null, ended_at: null, body: null, fields: [{ label: "PR", url: null }, { label: "cost", value: null }] },
  ]);
  expect(titles(container)).toEqual(["ok", "gap"]);
  const [, e] = entriesOf(container);
  // started, ended, two fields, body
  expect(e.textContent!.match(/not recorded/g)!.length).toBe(5);
  expect(e.querySelector("a")).toBeNull();
});

test("a malformed field value does not discard the surface or its siblings", () => {
  const V = "1.0";
  for (const bad of [{ "@path": "/__proto__/x" }, { "@path": "/constructor" }, { "@bogus": 1 }, { call: "x" }]) {
    const { container } = render(
      <Surfaces
        messages={[
          { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
          {
            version: V,
            updateComponents: {
              surfaceId: "s",
              components: [
                { id: "root", component: "Column", children: ["h", "t"] },
                { id: "h", component: "Heading", text: "sibling" },
                { id: "t", component: "Timeline", entries: [{ title: "ok", status: "done", fields: [{ label: "l", value: bad }] }] },
              ],
            },
          },
        ]}
      />,
    );
    expect(container.textContent, JSON.stringify(bad)).toContain("sibling");
    cleanup();
  }
});

test("a collapsed JSON body is held as recorded and only re-indented on expansion; deep nesting stays small", () => {
  const deep = "[".repeat(2000) + "1" + "]".repeat(2000);
  const { container } = show([{ title: "deep", status: "done", body: deep }]);
  const [e] = entriesOf(container);
  const part = () => e.querySelector("[data-slot=trace-collapsible-content]")!.textContent!;
  expect(part()).toBe(deep);
  open(e);
  // Indentation is capped, so the output grows linearly with depth.
  expect(part().length).toBeLessThan(deep.length * 40);
  expect(part().replace(/\s/g, "")).toBe(deep);
});

test("a component asking for another catalog keeps its @catalogId and is not rendered by Sortyard's", () => {
  const V = "1.0";
  const { container } = render(
    <Surfaces
      messages={[
        { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
        {
          version: V,
          updateComponents: {
            surfaceId: "s",
            components: [{ id: "root", component: "Timeline", "@catalogId": "https://example.com/other", entries: [{ title: "foreign", status: "done" }] }],
          },
        },
      ]}
    />,
  );
  expect(container.textContent).not.toContain("foreign");
});

// --- A Timeline bound to a data-model list (sy-console-timeline-rows-v2) ---

const STAY_ROW = { title: "state", started_at: "entered_at", ended_at: "left_at", fields: [{ label: "Owner", key: "owner" }, { label: "Cost", key: "run/cost" }] };

function showBound(timeline: Record<string, unknown>, data: unknown) {
  const V = "1.0";
  return render(
    <Surfaces
      messages={[
        { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
        { version: V, updateComponents: { surfaceId: "s", components: [{ id: "root", component: "Timeline", ...timeline }] } },
        { version: V, updateDataModel: { surfaceId: "s", path: "/", value: data } },
      ]}
    />,
  );
}

const meta = (e: HTMLElement) => e.textContent!;

test("CASE 1: a bound Timeline renders one entry per row, in row order, from the row fields it names", () => {
  const stays = [
    { state: "building", entered_at: "2026-01-01T00:00:00Z", left_at: "2026-01-01T00:01:05Z", owner: "worker", run: { cost: "$1" } },
    { state: "reviewing", entered_at: "2026-01-01T00:02:00Z", left_at: "2026-01-01T00:03:00Z", owner: "reviewer", run: { cost: "$2" } },
    { state: "checking", entered_at: "2026-01-01T00:04:00Z", left_at: null, owner: "ci", run: { cost: "$3" } },
  ];
  const { container } = showBound({ rows: { "@path": "/chain/stays" }, row: STAY_ROW }, { chain: { stays } });
  expect(titles(container)).toEqual(["building", "reviewing", "checking"]);
  const [first, second, third] = entriesOf(container);
  expect(meta(first)).toContain("started: 2026-01-01T00:00:00Z");
  expect(meta(first)).toContain("ended: 2026-01-01T00:01:05Z");
  expect(first.querySelector("[data-slot=trace-line]")!.textContent).toContain("1m 05s");
  const fields = (e: HTMLElement) => Array.from(e.querySelectorAll("dl > div")).map((d) => [d.querySelector("dt")!.textContent, d.querySelector("dd")!.textContent]);
  expect(fields(first)).toEqual([["Owner", "worker"], ["Cost", "$1"]]);
  expect(fields(second)).toEqual([["Owner", "reviewer"], ["Cost", "$2"]]);
  expect(fields(third)).toEqual([["Owner", "ci"], ["Cost", "$3"]]);
  expect(meta(third)).toContain("started: 2026-01-01T00:04:00Z");
});

test("CASE 1: a literal entries list renders as before beside a bound one", () => {
  const { container } = show([{ title: "literal", status: "error" }]);
  expect(titles(container)).toEqual(["literal"]);
  expect(container.querySelector("[data-slot=trace-line]")!.textContent).toContain("error");
});

test("CASE 2: a row with no end is running, one with an end done; a missing named field is not recorded", () => {
  const { container } = showBound(
    { rows: { "@path": "/stays" }, row: STAY_ROW },
    { stays: [{ state: "built", entered_at: "2026-01-01T00:00:00Z", left_at: "2026-01-01T00:01:00Z" }, { state: "open", entered_at: "2026-01-01T00:02:00Z" }] },
  );
  const [done, running] = entriesOf(container);
  const line = (e: HTMLElement) => e.querySelector("[data-slot=trace-line]")!.textContent!;
  expect(line(done)).toContain("done");
  expect(line(running)).toContain("running");
  // Owner and Cost are not in either row; the open row has no end either.
  expect(meta(done).match(/not recorded/g)!.length).toBe(3); // two fields, body
  expect(meta(running).match(/not recorded/g)!.length).toBe(4); // end, two fields, body
  expect(container.textContent).not.toMatch(/error|failed/i);
});

test("CASE 2: a row that does not hold its named title, or holds it as a list or object, shows the title as not recorded", () => {
  const { container } = showBound(
    { rows: { "@path": "/stays" }, row: STAY_ROW },
    { stays: [{ entered_at: "2026-01-01T00:00:00Z" }, { state: "", entered_at: "a" }, { state: ["x"] }, { state: { a: 1 } }, { state: "named" }] },
  );
  expect(titles(container)).toEqual(["not recorded", "not recorded", "not recorded", "not recorded", "named"]);
  expect(container.textContent).not.toMatch(/error|failed/i);
});

test.each([
  ["an empty list", { stays: [] }],
  ["an absent list", {}],
  ["a list path that holds no list", { stays: "nope" }],
])("CASE 2: %s renders the empty note, not an error", (_name, data) => {
  const { container } = showBound({ rows: { "@path": "/stays" }, row: STAY_ROW, empty: "No stays yet" }, data);
  expect(entriesOf(container)).toEqual([]);
  expect(container.textContent).toContain("No stays yet");
  expect(container.textContent).not.toMatch(/error|failed/i);
  cleanup();
  const plain = showBound({ rows: { "@path": "/stays" }, row: STAY_ROW }, data);
  expect(plain.container.textContent).toContain("No entries");
});

test.each(HOSTILE)("a bound row's values and the field labels are inert text: %s", (h) => {
  const { container } = showBound(
    { rows: { "@path": "/stays" }, row: { ...STAY_ROW, fields: [{ label: h, key: "owner" }] } },
    { stays: [{ state: h, entered_at: h, left_at: h, owner: h }] },
  );
  expect(container.querySelector("a, script, img, b, strong, em")).toBeNull();
  expect(container.textContent!.split(h).length - 1).toBe(5);
});

test("a bound Timeline that also carries entries, or names no row fields, is refused by the schema", () => {
  for (const bad of [
    { entries: [], rows: { "@path": "/stays" }, row: STAY_ROW },
    { rows: { "@path": "/stays" } },
    { row: STAY_ROW },
    { rows: { "@path": "/stays" }, row: { title: "state" } },
  ]) {
    const { container } = showBound(bad, { stays: [{ state: "x", entered_at: "a", left_at: "b" }] });
    expect(entriesOf(container), JSON.stringify(bad)).toEqual([]);
    cleanup();
  }
});

// --- The item's screen (/console/items/<id>) ---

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
