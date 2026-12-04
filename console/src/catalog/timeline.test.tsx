// Timeline (DESIGN §6.0): entries in order with status, duration and fields; each expands to a
// Code Block body; an absent value is its own "not recorded" state.
import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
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

test("a body bound to a list of strings shows one per line; an empty list is not recorded", () => {
  const V = "1.0";
  const { container } = render(
    <Surfaces
      messages={[
        { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
        {
          version: V,
          updateComponents: {
            surfaceId: "s",
            components: [
              {
                id: "root",
                component: "Timeline",
                entries: [
                  { title: "Checked", status: "done", body: { "@path": "/v/checked" } },
                  { title: "Evidence", status: "done", body: { "@path": "/v/evidence" } },
                ],
              },
            ],
          },
        },
        { version: V, updateDataModel: { surfaceId: "s", path: "/", value: { v: { checked: ["tests pass", "<b>x</b>"], evidence: [] } } } },
      ]}
    />,
  );
  const [checked, evidence] = entriesOf(container);
  open(checked);
  expect(checked.querySelector("[data-slot=code-block] pre code")!.textContent).toBe("tests pass\n<b>x</b>");
  expect(checked.querySelector("b")).toBeNull();
  expect(evidence.textContent).toContain("body: not recorded");
});
