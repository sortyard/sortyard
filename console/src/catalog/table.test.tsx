// Table: rows from the data model, client-side sort, the empty state and row links by template.
import { cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, test } from "vitest";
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
    // A param the template does not use leaves no link; so does no route.
    for (const extra of [{ route: "/overview", linkFields: [{ name: "id", field: "name" }] }, {}]) {
      const r = table(extra, { rows: ROWS });
      expect(r.container.querySelector("a, [href]")).toBeNull();
      expect(col(r.container, 0)).toEqual(["b", "a", "c"]);
      cleanup();
    }
    // An unknown route is an invalid component: nothing renders, nothing throws.
    expect(table({ route: "javascript:alert(1)" }, { rows: ROWS }).container.querySelector("a, [href]")).toBeNull();
  });

  test("hostile cell values are text nodes", () => {
    const { container } = table({ route: "/overview" }, { rows: [{ name: "<img src=x onerror=alert(1)>", state: "<b>x</b>", n: "@here", age: "javascript:1" }] });
    expect(container.querySelector("img, b")).toBeNull();
    expect(container.textContent).toContain("<img src=x onerror=alert(1)>");
    expect(container.textContent).toContain("<b>x</b>");
    expect(container.textContent).toContain("javascript:1");
  });
});
