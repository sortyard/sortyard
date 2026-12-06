// Board (DESIGN §6 view 1): items group into columns in order, each card shows id, title, owner,
// age, reason and blockers, and links to its route. Read-only.
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, test } from "vitest";
import { CATALOG_ID } from "./registry";
import { Surfaces } from "./Surfaces";
import { formatAge, isValidComponent } from "./components";

afterEach(cleanup);

const items = [
  { id: "sy-a", title: "Alpha", owner: "worker-1", state: "running", state_kind: "active", age_seconds: 125 },
  { id: "sy-b", title: "Beta", state: "waiting", state_kind: "blocked", age_seconds: 90061, reason: "needs a credential", blocked_by: ["sy-a", "sy-z"] },
  { id: "sy-c", title: "Gamma", state: "running", state_kind: "active", age_seconds: 3 },
  { id: "sy-d", title: "Delta", state: "done", state_kind: "ended", age_seconds: 0 },
];

function board(props: Record<string, unknown>, data: Record<string, unknown> = {}) {
  const messages = [
    { version: "1.0", createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
    { version: "1.0", updateComponents: { surfaceId: "s", components: [{ id: "root", component: "Board", ...props }] } },
    { version: "1.0", updateDataModel: { surfaceId: "s", path: "/", value: data } },
  ];
  return render(<Surfaces messages={messages} />).container;
}

const columnsOf = (c: HTMLElement) =>
  Array.from(c.querySelectorAll("section")).map((s) => ({
    title: s.querySelector("h4 > span")?.textContent,
    cards: Array.from(s.querySelectorAll(":scope > a, :scope > div")).map((x) => x.textContent ?? ""),
  }));

describe("Board", () => {
  test("groups into columns in the given order, then by first appearance", () => {
    const c = board({
      items,
      group_by: "state",
      columns: [
        { value: "waiting", title: "Waiting" },
        { value: "running" },
        { value: "empty" },
      ],
    });
    const cols = columnsOf(c);
    expect(cols.map((x) => x.title)).toEqual(["Waiting", "running", "empty", "done"]);
    expect(cols.map((x) => x.cards.length)).toEqual([1, 2, 0, 1]);
    expect(cols[1].cards[0]).toContain("Alpha");
    expect(cols[1].cards[1]).toContain("Gamma");
  });

  test("groups by state_kind, from a data-model list", () => {
    const c = board({ items: { "@path": "/items" }, group_by: "state_kind" }, { items });
    expect(columnsOf(c).map((x) => x.title)).toEqual(["active", "blocked", "ended"]);
  });

  test("a card shows id, title, owner, age, reason and blockers", () => {
    const c = board({ items, group_by: "state" });
    const text = c.textContent ?? "";
    for (const s of ["sy-a", "Alpha", "worker-1", "2m 5s", "Reason: needs a credential", "Blocked by: sy-a, sy-z", "1d 1h"]) expect(text).toContain(s);
    // No reason or blockers where there are none.
    const alpha = Array.from(c.querySelectorAll("section div")).find((d) => d.textContent?.includes("Alpha") && d.className.includes("rounded"))!;
    expect(alpha.textContent).not.toContain("Reason");
    expect(alpha.textContent).not.toContain("Blocked");
  });

  test("each card links to its route; the id fills id_param", () => {
    const c = board({ items, group_by: "state", route: "/overview" });
    expect(Array.from(c.querySelectorAll("a")).map((a) => a.getAttribute("href"))).toEqual(Array(4).fill("#/overview"));
  });

  test("an id_param fills the route's placeholder, one href per item", () => {
    const c = board({ items, group_by: "state", route: "/items/{id}", id_param: "id" });
    expect(Array.from(c.querySelectorAll("a")).map((a) => a.getAttribute("href")).sort()).toEqual(
      items.map((i) => `#/items/${i.id}`).sort(),
    );
  });

  test("the saved item route /items/{item_id} links each card, literal or bound", () => {
    const want = items.map((i) => `#/items/${i.id}`).sort();
    const c = board({ items, group_by: "state", route: "/items/{item_id}", id_param: "item_id" });
    expect(Array.from(c.querySelectorAll("a")).map((a) => a.getAttribute("href")).sort()).toEqual(want);
    cleanup();
    const b = board({ items, group_by: "state", route: { "@path": "/r" }, id_param: "item_id" }, { r: "/items/{item_id}" });
    expect(Array.from(b.querySelectorAll("a")).map((a) => a.getAttribute("href")).sort()).toEqual(want);
  });

  test("id_param defaults to the template's one placeholder; an id with a slash is one encoded segment", () => {
    const c = board({ items: [{ ...items[0], id: "group/ITEM-1" }], group_by: "state", route: "/items/{id}" });
    expect(c.querySelector("a")?.getAttribute("href")).toBe("#/items/group%2FITEM-1");
    cleanup();
    const d = board({ items, group_by: "state" });
    expect(d.querySelectorAll("a").length).toBe(4);
    // The default route is the Shell's item destination, not the Overview (where Table rows link).
    expect(Array.from(d.querySelectorAll("a")).map((x) => x.getAttribute("href")).sort()).toEqual(items.map((i) => `#/items/${i.id}`).sort());
  });

  test("a route that is unknown, or whose placeholder is not the id_param, leaves cards unlinked", () => {
    // An unknown literal route leaves the cards, unlinked, as the same route from a binding does.
    const literal = board({ items, group_by: "state", route: "/nowhere" });
    expect(literal.querySelector("a")).toBeNull();
    const text = literal.textContent ?? "";
    for (const s of ["Alpha", "Reason: needs a credential", "Blocked by: sy-a, sy-z", "/nowhere"]) expect(text).toContain(s);
    const shown = columnsOf(literal);
    expect(shown.map((x) => x.cards.length)).toEqual([2, 1, 1]);
    cleanup();
    const bound = board({ items, group_by: "state", route: { "@path": "/r" } }, { r: "/nowhere" });
    expect(bound.querySelector("a")).toBeNull();
    expect(columnsOf(bound)).toEqual(shown);
    cleanup();
    const c = board({ items, group_by: "state", route: "/items/{id}", id_param: "other" });
    expect(c.querySelector("a")).toBeNull();
    expect(c.textContent).toContain("Alpha");
  });

  test("is read-only: nothing draggable, no controls", () => {
    const c = board({ items, group_by: "state", route: "/overview" });
    expect(c.querySelector("[draggable=true], button, input")).toBeNull();
    // Anchors are natively draggable unless told otherwise.
    const l = board({ items, group_by: "state" });
    const anchors = Array.from(l.querySelectorAll("a"));
    expect(anchors.length).toBeGreaterThan(0);
    for (const a of anchors) expect(a.getAttribute("draggable")).toBe("false");
  });

  test("a static valid route keeps its links", () => {
    const c = board({ items, group_by: "state", route: "/overview", id_param: "id" });
    expect(c.querySelectorAll("a").length).toBe(4);
    expect(c.querySelector("a")?.getAttribute("href")).toBe("#/overview");
  });

  test("no items shows an empty board; an invalid component renders nothing", () => {
    expect(board({ items: [], group_by: "state" }).textContent).toContain("No items");
    cleanup();
    expect(board({ items, group_by: "owner" }).textContent).toBe("");
  });

  test("formatAge", () => {
    expect([0, 59, 60, 3600, 90061, "7", -1, "x", null].map(formatAge)).toEqual(["0s", "59s", "1m", "1h", "1d 1h", "7s", "", "", ""]);
  });
});

describe("Board links from model text", () => {
  test("an id that is not plain segments leaves its card unlinked", () => {
    const c = board({ items: [{ ...items[0], id: "**bold**" }], group_by: "state" });
    expect(c.querySelector("a")).toBeNull();
  });
  test("a supplied route that resolves to nothing leaves cards unlinked", () => {
    const c = board({ items, group_by: "state", route: { "@path": "/target" } });
    expect(c.querySelector("a")).toBeNull();
  });
});

describe("Board items as the API lists them", () => {
  // getProjectQueue: nullable fields, and fields a card does not show.
  const queue = [
    { id: "sy-q", title: "Queued", milestone_id: null, risk_tier: "low", state: null, owner: null, limit: null, reason: null, entered_at: null, age_seconds: 7, blocked_by: [], ended_blockers: {} },
    { id: "sy-w", title: "Waiting", milestone_id: "m1", risk_tier: null, state: "waiting", owner: "worker-1", limit: "limit-text", reason: "needs a credential", entered_at: "2026-12-03T00:00:00+00:00", age_seconds: 90061, blocked_by: ["sy-q"], ended_blockers: { "sy-x": "withdrawn" } },
  ];
  const cardsOf = (c: HTMLElement) => columnsOf(c).map((x) => ({ title: x.title, cards: x.cards }));

  test("render inline as they do through a binding", () => {
    const inline = board({ items: queue, group_by: "state" });
    const shown = cardsOf(inline);
    expect(shown.map((x) => x.title)).toEqual(["(none)", "waiting"]);
    const text = inline.textContent ?? "";
    for (const s of ["Queued", "Waiting", "worker-1", "Reason: needs a credential", "Blocked by: sy-q", "1d 1h"]) expect(text).toContain(s);
    for (const s of ["low", "m1", "withdrawn", "limit-text", "null"]) expect(text).not.toContain(s);
    expect(inline.querySelectorAll("a").length).toBe(2);
    cleanup();
    const bound = board({ items: { "@path": "/items" }, group_by: "state" }, { items: queue });
    expect(cardsOf(bound)).toEqual(shown);
  });
});

describe("Board extra item fields", () => {
  test("an extra field holding a reserved key is dropped, not a reason to discard the surface", () => {
    const extra = [{ ...items[0], meta: { "@note": "x" }, other: { "@path": "/p" } }, items[1]];
    const messages = [
      { version: "1.0", createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
      {
        version: "1.0",
        updateComponents: {
          surfaceId: "s",
          components: [
            { id: "root", component: "Column", children: ["b", "t"] },
            { id: "b", component: "Board", items: extra, group_by: "state" },
            { id: "t", component: "Text", text: "sibling" },
          ],
        },
      },
    ];
    const c = render(<Surfaces messages={messages} />).container;
    const text = c.textContent ?? "";
    for (const s of ["Alpha", "Beta", "sibling", "Reason: needs a credential"]) expect(text).toContain(s);
    expect(text).not.toContain("@note");
  });
  test("an id the catalog has always linked (legacy~7, _imported) still links", () => {
    const c = board({ items: [{ id: "legacy~7", title: "L", state: "x" }, { id: "_imported", title: "I", state: "x" }, { id: "lane:job", title: "J", state: "x" }], group_by: "state" });
    expect(Array.from(c.querySelectorAll("a")).map((a) => a.getAttribute("href"))).toEqual([
      "#/items/legacy~7",
      "#/items/_imported",
      "#/items/lane%3Ajob",
    ]);
  });

  test("a literal ended_blockers keyed constructor or toString names the terminal state", () => {
    const c = board({
      items: [{ id: "sy-q", title: "Q", state: "queued", blocked_by: ["constructor", "toString"], ended_blockers: { constructor: "withdrawn", toString: "abandoned" } }],
      group_by: "state",
    });
    expect(c.textContent).toContain("Blocked by: constructor (withdrawn), toString (abandoned)");
  });

  test("a legacy ended_blockers value that is not a string names no state", () => {
    const c = board({
      items: [{ id: "sy-q", title: "Q", state: "queued", blocked_by: ["sy-x", "sy-y"], ended_blockers: { "sy-x": 5, "sy-y": true } }],
      group_by: "state",
    });
    expect(c.textContent).toContain("Blocked by: sy-x, sy-y");
    expect(c.textContent).not.toContain("(5)");
    expect(c.textContent).not.toContain("(true)");
  });

  test("an ended_blockers array (an older saved Board's) is valid and not read; a map is valid", () => {
    const raw = {
      id: "b",
      component: "Board",
      items: [{ id: "sy-q", title: "Q", state: "queued", blocked_by: ["sy-x"], ended_blockers: [["sy-x", "withdrawn"]] }],
      group_by: "state",
    };
    expect(isValidComponent(raw)).toBe(true);
    expect(isValidComponent({ ...raw, items: [{ ...raw.items[0], ended_blockers: [] }] })).toBe(true);
    expect(isValidComponent({ ...raw, items: [{ ...raw.items[0], ended_blockers: { "sy-x": 5 } }] })).toBe(true);
    expect(isValidComponent({ ...raw, items: [{ ...raw.items[0], ended_blockers: { "sy-x": "withdrawn" } }] })).toBe(true);
    const text = board({ items: raw.items, group_by: raw.group_by }).textContent;
    expect(text).toContain("Blocked by: sy-x");
    expect(text).not.toContain("withdrawn");
  });

  test("a binding-shaped entry in a legacy ended_blockers array is not read: a failed read there keeps the cards", () => {
    const messages = [
      { version: "1.0", createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
      {
        version: "1.0",
        updateComponents: {
          surfaceId: "s",
          components: [{ id: "root", component: "Board", group_by: "state", items: [{ id: "sy-q", title: "Q", state: "queued", ended_blockers: [{ "@path": "/gone" }] }] }],
        },
      },
    ];
    const c = render(<Surfaces messages={messages} failed={[{ path: "/gone", error: "read failed" }]} />).container;
    expect(c.textContent).toContain("Q");
    expect(c.textContent).not.toContain("read failed");
  });

  test("a binding-shaped entry nested in a legacy ended_blockers map is not read: a failed read there keeps the cards", () => {
    const messages = [
      { version: "1.0", createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
      {
        version: "1.0",
        updateComponents: {
          surfaceId: "s",
          components: [{ id: "root", component: "Board", group_by: "state", items: [{ id: "sy-q", title: "Q", state: "queued", blocked_by: ["sy-x"], ended_blockers: { "sy-x": [{ "@path": "/gone" }] } }] }],
        },
      },
    ];
    const c = render(<Surfaces messages={messages} failed={[{ path: "/gone", error: "read failed" }]} />).container;
    expect(c.textContent).toContain("Q");
    expect(c.textContent).toContain("Blocked by: sy-x");
    expect(c.textContent).not.toContain("read failed");
  });
});
