// Table: rows from the data model, client-side sort, the empty state and row links by template.
import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import { CATALOG_ID } from "./registry";
import { Surfaces } from "./Surfaces";

afterEach(cleanup);

const COLUMNS = [
  { key: "name", header: "Name", kind: "link" },
  { key: "state", header: "State", kind: "state" },
  { key: "n", header: "Count", kind: "count" },
  { key: "age", header: "Age", kind: "age" },
];
const ROWS = [
  { name: "b", state: "ok", n: 10, age: 7200 },
  { name: "a", state: "bad", n: 9, age: 30 },
  { name: "c", state: "ok", n: 100, age: 90 },
];

function table(extra: Record<string, unknown>, data: unknown) {
  const messages = [
    { version: "1.0", createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
    { version: "1.0", updateComponents: { surfaceId: "s", components: [{ id: "root", component: "Table", columns: COLUMNS, rows: { "@path": "/rows" }, ...extra }] } },
    { version: "1.0", updateDataModel: { surfaceId: "s", path: "/", value: data } },
  ];
  return render(<Surfaces messages={messages} />);
}
const col = (c: HTMLElement, i: number) => Array.from(c.querySelectorAll("tbody tr")).map((r) => r.children[i].textContent);

describe("Table", () => {
  test("rows render from the data model", () => {
    const { container } = table({}, { rows: ROWS });
    expect(col(container, 0)).toEqual(["b", "a", "c"]);
    expect(col(container, 3)).toEqual(["2h", "30s", "1m"]);
    expect(Array.from(container.querySelectorAll("th")).map((h) => h.textContent)).toEqual(["Name", "State", "Count", "Age"]);
  });

  test("sorts by a column, numbers as numbers, and toggles back", () => {
    const { container } = table({}, { rows: ROWS });
    const header = (i: number) => container.querySelectorAll("th button")[i] as HTMLElement;
    fireEvent.click(header(0));
    expect(col(container, 0)).toEqual(["a", "b", "c"]);
    fireEvent.click(header(0));
    expect(col(container, 0)).toEqual(["c", "b", "a"]);
    fireEvent.click(header(0));
    expect(col(container, 0)).toEqual(["b", "a", "c"]);
    fireEvent.click(header(2));
    expect(col(container, 2)).toEqual(["9", "10", "100"]);
    fireEvent.click(header(3));
    expect(col(container, 0)).toEqual(["a", "c", "b"]);
  });

  test("an empty or missing list shows 'no rows', or the empty text, never an error", () => {
    for (const data of [{ rows: [] }, {}, { rows: "nope" }, { rows: [null, 3] }]) {
      const { container } = table({}, data);
      expect(col(container, 0)).toEqual(["no rows"]);
      expect(container.textContent).toContain("Name");
      cleanup();
    }
    const { container } = table({ empty: "<b>nothing</b>" }, { rows: [] });
    expect(container.textContent).toContain("<b>nothing</b>");
    expect(container.querySelector("b")).toBeNull();
  });

  test("link cells link to the route template; anything else is text", () => {
    const ok = table({ route: "/overview" }, { rows: ROWS });
    expect(Array.from(ok.container.querySelectorAll("a")).map((a) => a.getAttribute("href"))).toEqual(["#/overview", "#/overview", "#/overview"]);
    cleanup();
    // Row fields fill the template's placeholders, percent-encoded as one segment each.
    const t = table({ route: "/overview/{id}", linkFields: [{ name: "id", field: "name" }] }, { rows: [{ name: "a b/c?#%" }, { name: "x" }, { name: "" }, { name: ".." }, { name: "." }] });
    expect(Array.from(t.container.querySelectorAll("a")).map((a) => a.getAttribute("href"))).toEqual(["#/overview/a%20b%2Fc%3F%23%25", "#/overview/x", "#/overview/%2E%2E", "#/overview/%2E"]);
    cleanup();
    // A param the template does not use, or a placeholder left unfilled, leaves no link; so does no route.
    for (const extra of [{ route: "/overview", linkFields: [{ name: "id", field: "name" }] }, { route: "/overview/{id}" }, {}]) {
      const r = table(extra, { rows: ROWS });
      expect(r.container.querySelector("a, [href]")).toBeNull();
      expect(col(r.container, 0)).toEqual(["b", "a", "c"]);
      cleanup();
    }
    // An unknown route is an invalid component: nothing renders, nothing throws.
    expect(table({ route: "javascript:alert(1)" }, { rows: ROWS }).container.querySelector("a, [href]")).toBeNull();
  });

  test("hostile cell values are text nodes", () => {
    const { container } = table({ route: "/overview" }, { rows: [{ name: "<img src=x onerror=alert(1)>", state: "<b>x</b>", n: "<i>@here</i>", age: "javascript:1" }] });
    expect(container.textContent).toContain("<i>@here</i>");
    expect(container.querySelector("i")).toBeNull();
    expect(container.querySelector("img, b")).toBeNull();
    expect(container.textContent).toContain("<img src=x onerror=alert(1)>");
    expect(container.textContent).toContain("<b>x</b>");
    expect(container.textContent).toContain("javascript:1");
  });

  // The tests at the 500-row cap render one column: the cap and its order are what they check,
  // and rendering 501 rows of four columns twice could pass vitest's 5 s on a loaded runner.
  const ONE_COUNT = { columns: [{ key: "n", header: "Count", kind: "count" }] };

  test("every row is reachable: sorting precedes the 500-row cap, and the cap is stated", () => {
    const rows = Array.from({ length: 501 }, (_, i) => ({ name: `r${i}`, n: 501 - i }));
    const { container } = table(ONE_COUNT, { rows });
    fireEvent.click(container.querySelectorAll("th button")[0]);
    expect(container.querySelectorAll("tbody tr")[0].children[0].textContent).toBe("1");
    expect(container.querySelectorAll("tbody tr")).toHaveLength(501);
    expect(container.textContent).toContain("showing the first 500 of 501 rows; 1 not shown");
  });

  test("a row field key need not be an identifier", () => {
    const { container } = table(
      { columns: [{ key: "project-id", header: "P", kind: "link" }], route: "/overview/{id}", linkFields: [{ name: "id", field: "project-id" }] },
      { rows: [{ "project-id": "p1" }] },
    );
    expect(container.querySelector("a")?.getAttribute("href")).toBe("#/overview/p1");
  });

  test("show more rows reaches rows past the cap, even when all tie", () => {
    const rows = Array.from({ length: 501 }, (_, i) => ({ name: "same", n: 1, last: i }));
    const { container, getByText } = table(ONE_COUNT, { rows });
    expect(container.querySelectorAll("tbody tr")).toHaveLength(501);
    fireEvent.click(getByText("show more rows"));
    expect(container.querySelectorAll("tbody tr")).toHaveLength(501);
    expect(container.textContent).not.toContain("not shown");
  });

  test("mixed count values sort in one consistent order", () => {
    const { container } = table({}, { rows: [{ n: 2 }, { n: "1x" }, { n: 10 }] });
    fireEvent.click(container.querySelectorAll("th button")[2]);
    expect(col(container, 2)).toEqual(["2", "10", "1x"]);
  });

  test("columns sharing a row key sort and are marked independently", () => {
    const { container } = table(
      { columns: [{ key: "n", header: "Text", kind: "text" }, { key: "n", header: "Count", kind: "count" }] },
      { rows: [{ n: 10 }, { n: 9 }] },
    );
    fireEvent.click(container.querySelectorAll("th button")[1]);
    expect(col(container, 1)).toEqual(["9", "10"]);
    expect(Array.from(container.querySelectorAll("th")).map((h) => h.getAttribute("aria-sort"))).toEqual([null, "ascending"]);
  });

  test("age sort reads the clock once per sort", () => {
    const base = Date.parse("2024-01-01T00:00:00Z");
    let t = base;
    vi.spyOn(Date, "now").mockImplementation(() => (t += 2));
    const older = "2023-12-31T23:59:00.000Z";
    const newer = "2023-12-31T23:59:00.001Z";
    const { container } = table({ columns: [{ key: "at", header: "At", kind: "age" }, { key: "id", header: "Id", kind: "text" }] }, { rows: [{ at: newer, id: "newer" }, { at: older, id: "older" }] });
    fireEvent.click(container.querySelector("th button") as HTMLElement);
    vi.restoreAllMocks();
    // Ascending age: the newer timestamp (smaller age) first.
    expect(col(container, 1)).toEqual(["newer", "older"]);
  });
});

describe("Table columns within a row's nested object", () => {
  const EVENTS = [
    { seq: 1, transition: { from: null, to: "building" }, facts: {} },
    {
      seq: 2,
      transition: { from: "reviewing", to: "merging" },
      facts: { verdict: { verdict: "approved", checked: ["tests", "diff"], evidence: ["ci green"], reviewer: { provider: "anthropic", model: "m" } } },
    },
    { seq: 3, transition: "odd", facts: { verdict: "not an object" } },
    {
      seq: 4,
      transition: { from: "reviewing", to: "fixing" },
      facts: { verdict: { verdict: "findings", findings: [{ key: "sqli", kind: "security", text: "raw SQL" }, { key: "nit", text: "typo" }] } },
    },
  ];
  const NESTED = [
    { key: "to", within: ["transition"], header: "Entered", kind: "state" },
    { key: "verdict", within: ["facts", "verdict"], header: "Verdict", kind: "text" },
    { key: "model", within: ["facts", "verdict", "reviewer"], header: "Model", kind: "text" },
    { key: "checked", within: ["facts", "verdict"], header: "Checked", kind: "text" },
    { key: "findings", within: ["facts", "verdict"], header: "Findings", kind: "text" },
  ];

  test("a timeline event's facts.verdict is shown, a list one per line, a missing step as absent", () => {
    const { container } = table({ columns: NESTED }, { rows: EVENTS });
    expect(col(container, 0)).toEqual(["building", "merging", "", "fixing"]);
    expect(col(container, 1)).toEqual(["", "approved", "", "findings"]);
    expect(col(container, 2)).toEqual(["", "m", "", ""]);
    expect(col(container, 3)).toEqual(["", "tests\ndiff", "", ""]);
    // An earlier review's findings stay readable on its own transition, one per line.
    expect(col(container, 4)).toEqual(["", "", "", "sqli: security: raw SQL\nnit: typo"]);
  });

  test("sorts by a nested column", () => {
    const { container } = table({ columns: NESTED }, { rows: EVENTS });
    fireEvent.click(container.querySelectorAll("th button")[1] as HTMLElement);
    expect(col(container, 1)).toEqual(["", "", "approved", "findings"]);
  });
});
