// Timeline (DESIGN §6.0): entries in order with status, duration and fields; each expands to a
// Code Block body; an absent value is its own "not recorded" state.
import { cleanup, render } from "@testing-library/react";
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

test("entries render in order with status, duration and fields", () => {
  const { container } = show([
    { title: "first", status: "done", started_at: "2026-01-01T00:00:00Z", ended_at: "2026-01-01T00:01:05Z", fields: [{ label: "cost", value: "$1" }] },
    { title: "second", status: "running", started_at: "2026-01-01T00:02:00Z" },
    { title: "third", status: "error" },
    { title: "fourth", status: "pending" },
  ]);
  const items = Array.from(container.querySelectorAll("li"));
  expect(items.map((li) => li.querySelector("summary .font-semibold")?.textContent)).toEqual(["first", "second", "third", "fourth"]);
  expect(items[0].querySelector("summary")!.textContent).toContain("done");
  expect(items[0].querySelector("summary")!.textContent).toContain("1m 05s");
  expect(items[0].textContent).toContain("cost");
  expect(items[0].textContent).toContain("$1");
  expect(items[1].querySelector("summary")!.textContent).toContain("running");
  expect(items[2].querySelector("summary")!.textContent).toContain("error");
  expect(items[3].querySelector("summary")!.textContent).toContain("pending");
});

test("a line expands to a Code Block body, JSON pretty-printed, as plain text", () => {
  const { container } = show([
    { title: "log", status: "done", body: "<b>line</b>\nsecond" },
    { title: "detail", status: "done", body: '{"a":1,"b":[2]}' },
  ]);
  const [log, detail] = Array.from(container.querySelectorAll("li"));
  expect(log.querySelector("details")).not.toBeNull();
  expect(log.querySelector("pre code")!.textContent).toBe("<b>line</b>\nsecond");
  expect(log.querySelector("b")).toBeNull();
  expect(detail.querySelector("pre code")!.textContent).toBe(JSON.stringify({ a: 1, b: [2] }, null, 2));
});

test("absent values show as not recorded, never as a failure", () => {
  const { container } = show([
    { title: "gap", status: "absent", fields: [{ label: "PR" }, { label: "cost", value: "" }] },
  ]);
  const li = container.querySelector("li")!;
  expect(li.querySelector("summary")!.textContent).toContain("not recorded");
  expect(li.querySelector("summary")!.textContent).not.toContain("error");
  const text = li.textContent!;
  // status, started, ended, two fields, body
  expect(text.match(/not recorded/g)!.length).toBe(6);
  expect(text).not.toMatch(/error|failed/i);
});

test("a field links only for an http/https url", () => {
  const { container } = show([
    { title: "t", status: "done", fields: [{ label: "PR", value: "#1", url: "https://example.com/1" }, { label: "bad", value: "x", url: "javascript:alert(1)" }] },
  ]);
  const links = container.querySelectorAll("a");
  expect(links).toHaveLength(1);
  expect(links[0].getAttribute("href")).toBe("https://example.com/1");
  expect(container.textContent).toContain("javascript:alert(1)");
});
