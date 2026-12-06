// Every Text and Url prop of every registered component renders hostile strings as literal text:
// no element, attribute or link is created from them (CP-GENUI-EXPORT). Iterates REGISTRY and takes
// each component's Text and Url prop paths (nested ones included) from the schema, so a new
// component is covered without editing this file. The whole rendered DOM is compared with the same
// surface holding a benign string, so any added element or attribute fails, transformed or not.
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, test } from "vitest";
import schema from "../../../spec/console-catalog.schema.json";
import { CATALOG_ID, REGISTRY, type RegistryEntry } from "./registry";
import { Surfaces } from "./Surfaces";

afterEach(cleanup);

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

type Json = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
const defs = schema.$defs as Record<string, Json>;
const TEXTISH = new Set(["#/$defs/TextValue", "#/$defs/UrlValue", "#/$defs/RouteValue"]);
const refName = (ref: string): string => ref.slice("#/$defs/".length);
const deref = (ref: string): Json => {
  const name = refName(ref);
  return defs[name];
};

const BRANCHES = ["oneOf", "anyOf", "allOf"] as const;
const same = (a: string[], b: string[]) => a.length === b.length && a.every((x, i) => x === b[i]);

/** Paths (`["params", "*", "value"]`) of every prop the schema types Text, Url or Route, through
 * $ref, oneOf/anyOf/allOf, items and properties. */
function textPaths(node: Json, prefix: string[] = []): string[][] {
  if (node.$ref) return TEXTISH.has(node.$ref) ? [prefix] : textPaths(deref(node.$ref), prefix);
  const found: string[][] = [];
  for (const key of BRANCHES) for (const b of (node[key] ?? []) as Json[]) found.push(...textPaths(b, prefix));
  if (node.items) found.push(...textPaths(node.items, [...prefix, "*"]));
  // Only the component's own `id` and `component` are structural; a nested prop may use those names.
  for (const [k, v] of Object.entries((node.properties ?? {}) as Record<string, Json>)) {
    if (prefix.length === 0 && (k === "id" || k === "component")) continue;
    found.push(...textPaths(v, [...prefix, k]));
  }
  return found.filter((p, i) => found.findIndex((q) => same(p, q)) === i);
}

/**
 * A value for `node` with `leaf` at `path` and a benign stand-in ("x") everywhere else. `path` is
 * null off the selected path: the hostile string is injected into the selected prop only, so a
 * sibling that still renders cannot make the selected prop's assertion pass.
 */
function build(node: Json, path: string[] | null, leaf: unknown, top = true): unknown {
  if (node.$ref && TEXTISH.has(node.$ref)) return path !== null && path.length === 0 ? leaf : "x";
  if (node.$ref) return build(deref(node.$ref), path, leaf, top);
  for (const key of BRANCHES) {
    const branches = (node[key] ?? []) as Json[];
    if (!branches.length) continue;
    // The branch that holds the selected path (the first one off the path).
    const pick = path === null ? branches[0] : (branches.find((b) => textPaths(b).some((p) => same(p, path))) ?? branches[0]);
    // Branches beside an object's own properties constrain it (which props are required); they are
    // not alternative shapes: the object is built with the picked branch's required props added.
    if (node.properties) {
      const { [key]: _branches, ...rest } = node;
      const holding = path === null ? branches : branches.filter((b) => !path.length || (b.required ?? []).includes(path[0]));
      const chosen = holding[0] ?? branches[0];
      return build({ ...rest, required: [...(node.required ?? []), ...(chosen.required ?? [])] }, path, leaf, top);
    }
    return build(pick, path, leaf, top);
  }
  if (node.type === "array") return path === null || path.length === 0 ? [] : [build(node.items, path.slice(1), leaf, false)];
  if (node.type === "object") {
    const out: Json = {};
    for (const k of node.required ?? []) {
      if (top && (k === "id" || k === "component")) continue;
      out[k] = build(node.properties[k], path !== null && path[0] === k ? path.slice(1) : null, leaf, false);
    }
    if (path !== null && path.length) out[path[0]] = build(node.properties[path[0]], path.slice(1), leaf, false);
    return out;
  }
  if (node.const !== undefined) return node.const;
  if (node.enum) return node.enum[0];
  if (node.type === "number" || node.type === "integer") return node.minimum ?? (node.exclusiveMinimum !== undefined ? node.exclusiveMinimum + 1 : 0);
  if (node.type === "boolean") return false;
  return "p";
}

function component(entry: RegistryEntry, props: Json): Json[] {
  // The registry's valid fixture wins for every prop that carries no Text or Url (the generated
  // value for it is only a stand-in); a prop that does carry one takes the generated value.
  const carriers = new Set(textPaths(defs[entry.name]).map((p) => p[0]));
  const fixture = Object.fromEntries(Object.entries(entry.base).filter(([k]) => !carriers.has(k)));
  const root: Json = { id: "root", component: entry.name, ...entry.base, ...props, ...fixture };
  const out = [root];
  if (entry.childProp) {
    out.push({ id: "kid", component: "Text", text: "kid" });
    root[entry.childProp] = entry.childProp === "child" ? "kid" : ["kid"];
  }
  return out;
}

// Each message shape the bundled MessageProcessor accepts for the same surface.
type Shape = (components: Json[], data: Json) => unknown[];
const V = "1.0";
const SHAPES: Record<string, Shape> = {
  "top-level": (components, data) => [
    { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
    { version: V, updateComponents: { surfaceId: "s", components } },
    { version: V, updateDataModel: { surfaceId: "s", path: "/", value: data } },
  ],
  "inline createSurface": (components, data) => [
    { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID, components } },
    { version: V, updateDataModel: { surfaceId: "s", path: "/", value: data } },
  ],
  "nested batch": (components, data) => [
    {
      version: V,
      messages: [
        { version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
        { version: V, updateComponents: { surfaceId: "s", components } },
        { version: V, updateDataModel: { surfaceId: "s", path: "/", value: data } },
      ],
    },
  ],
  "normalized operations": (components, data) => [
    { type: "createSurface", surfaceId: "s", catalogId: CATALOG_ID },
    { type: "updateComponents", surfaceId: "s", components },
    { type: "updateDataModel", surfaceId: "s", path: "/", value: data },
  ],
};

/** The rendered DOM, every element with every attribute and value; text is a marker. */
function dom(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return "#text";
  if (!(node instanceof Element)) return "";
  const attrs = Array.from(node.attributes)
    .map((a) => `${a.name}=${JSON.stringify(a.value)}`)
    .sort()
    .join(" ");
  return `<${node.tagName.toLowerCase()} ${attrs}>${Array.from(node.childNodes).map(dom).join("")}</>`;
}

function show(messages: unknown[]) {
  const r = render(<Surfaces messages={messages} />);
  const out = { html: dom(r.container), container: r.container };
  return out;
}

function textNodes(container: Node): string[] {
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  const out: string[] = [];
  for (let n = walker.nextNode(); n; n = walker.nextNode()) out.push(n.nodeValue ?? "");
  return out;
}

describe.each(REGISTRY)("$name", (entry) => {
  const paths = textPaths(defs[entry.name]);
  test("its Text and Url props are found in the schema", () => {
    // Every prop the schema types Text, Url or Route, in any composition, is among the paths.
    for (const k of Object.keys(defs[entry.name].properties)) {
      if (k === "id" || k === "component") continue;
      if (/TextValue|UrlValue|RouteValue/.test(JSON.stringify(defs[entry.name].properties[k])))
        expect(paths.some((p) => p[0] === k), k).toBe(true);
    }
    if (entry.name !== "Column" && entry.name !== "Row" && entry.name !== "Card") expect(paths.length).toBeGreaterThan(0);
  });

  for (const [shapeName, shape] of Object.entries(SHAPES)) {
    for (const path of paths) {
      for (const via of ["literal", "path"] as const) {
        test.each(HOSTILE)(`${shapeName}: ${path.join(".")} (${via}) %s`, (h) => {
          const value = (leaf: string) => (via === "literal" ? leaf : { "@path": "/h" });
          const render1 = (leaf: string) => {
            const props = build(defs[entry.name], path, value(leaf)) as Json;
            return show(shape(component(entry, props), { h: leaf }));
          };
          const baseline = render1("ok");
          cleanup();
          const hostile = render1(h);
          expect(hostile.html, "the DOM differs from the benign one").toBe(baseline.html);
          expect(textNodes(hostile.container).some((t) => t.includes(h)), `${h} is not literal text`).toBe(true);
          for (const el of Array.from(hostile.container.querySelectorAll("*"))) {
            for (const attr of Array.from(el.attributes)) expect(attr.value.includes(h)).toBe(false);
          }
        });
      }
    }
  }

  // Props the schema does not declare never reach the DOM, whatever message shape carried them.
  const MIXINS: [string, Json][] = [
    ["@accessibility", { "@accessibility": { label: "@here", description: "@here", live: "assertive" } }],
    ["accessibility", { accessibility: { label: "@here", description: "@here" } }],
  ];
  for (const [shapeName, shape] of Object.entries(SHAPES)) for (const [mixinName, mixins] of MIXINS) {
    test(`${shapeName}: undeclared props (${mixinName}, aria-label, handlers) add nothing`, () => {
      const plain = component(entry, {});
      // (The processor itself refuses `@accessibility` and `accessibility` together.)
      const extra = plain.map((c) => ({
        ...c,
        ...mixins,
        "aria-label": "@here",
        role: "button",
        onClick: "@here",
        isValid: false,
        validationErrors: ["@here"],
        style: "@here",
      }));
      const baseline = show(shape(plain, {}));
      // The component's own content rendered (a text node inside the surface), so a surface the
      // processor dropped cannot pass this case by being empty.
      const baselineText = textNodes(baseline.container).filter((t) => t.trim() !== "");
      expect(baselineText.length).toBeGreaterThan(0);
      cleanup();
      const withExtra = show(shape(extra, {}));
      expect(withExtra.html).toBe(baseline.html);
      // ...and with the mixin it is the same own text, not a transformed one.
      expect(textNodes(withExtra.container).filter((t) => t.trim() !== "")).toEqual(baselineText);
      expect(withExtra.html).not.toContain("@here");
      expect(withExtra.container.textContent).not.toContain("@here");
      cleanup();
      // The surface does render: the shape is one the processor accepts.
      expect(baseline.html).toContain("<");
    });
  }

  test("renders with benign props", () => {
    const { container } = render(<Surfaces messages={SHAPES["top-level"](component(entry, build(defs[entry.name], null, "ok") as Json), {})} />);
    expect(container.querySelector("a2ui-surface, div")).not.toBeNull();
    expect(container.querySelector("script")).toBeNull();
  });
});

describe("the shapes are accepted by the processor", () => {
  for (const [name, shape] of Object.entries(SHAPES)) {
    test(name, () => {
      const { container } = render(<Surfaces messages={shape([{ id: "root", component: "Text", text: "seen" }], {})} />);
      expect(container.textContent).toBe("seen");
    });
  }
});

describe("hostile values the console does not link", () => {
  const link = REGISTRY.find((e) => e.name === "Link")!;
  const surfaceOf = (props: Json) => SHAPES["top-level"](component(link, props), {});
  test("a Url link is made only for http and https", () => {
    const ok = render(<Surfaces messages={surfaceOf({ label: "go", url: "https://example.com" })} />);
    const a = ok.container.querySelector("a")!;
    expect(a.getAttribute("href")).toBe("https://example.com/");
    expect(a.getAttribute("rel")).toBe("noopener noreferrer");
    ok.unmount();
    const BAD_URLS = ["javascript:alert(1)", "data:text/html,x", "ftp://x.y", "//x.y", "https:", " https://x.y", "https://x.y/ a", "https://x.y\\@evil", "<script>"];
    for (const url of BAD_URLS) {
      const bad = render(<Surfaces messages={surfaceOf({ label: "go", url })} />);
      expect(bad.container.querySelector("a, [href]"), url).toBeNull();
      expect(bad.container.textContent).toContain(url);
      bad.unmount();
    }
  });
  test("a known route links; an unknown route, an unused or repeated param, or a bad param is text and never throws", () => {
    const ok = render(<Surfaces messages={surfaceOf({ label: "go", route: "/overview" })} />);
    expect(ok.container.querySelector("a")!.getAttribute("href")).toBe("#/overview");
    ok.unmount();
    const cases: Json[] = [
      { label: "go", route: "/nowhere" },
      { label: "go", route: "/items/{id}", params: [{ name: "other", value: "x" }] },
      { label: "go", route: "/overview", params: [{ name: "id", value: "x" }] },
      { label: "go", route: "/overview", params: [{ name: "id", value: "x" }, { name: "id", value: "y" }] },
      { label: "go", route: "/overview", params: [{ name: "bad-name", value: "x" }] },
      { label: "go", route: "/overview", params: [{ name: "id", value: "\ud800" }] },
      { label: "go", route: "javascript:alert(1)" },
      // An http url beside an invalid route or param is no link either.
      { label: "go", url: "https://example.com", route: "/overview", params: [{ name: "id", value: "x" }] },
      { label: "go", url: "https://example.com", route: "/overview", params: [{ name: "id", value: "\ud800" }] },
      { label: "go", url: "https://example.com", route: "/nowhere" },
      { label: "go", url: "https://example.com", params: [{ name: "id", value: "x" }] },
      { label: "go", url: "https://example.com", route: "/overview", params: [{ name: 5, value: "x" }] },
      { label: "go", route: "/overview", params: [{ name: 5, value: "x" }] },
      { label: "go", route: "/overview", params: [{ name: null, value: "x" }] },
      // A param without a value, or with a numeric one, is rejected, not a reason to drop the surface.
      { label: "go", route: "/overview", params: [{ name: "id" }] },
      { label: "go", route: "/overview", params: [{ name: "id", value: 5 }] },
    ];
    for (const props of cases) {
      const r = render(<Surfaces messages={surfaceOf(props)} />);
      expect(r.container.querySelector("a, [href]"), JSON.stringify(props)).toBeNull();
      expect(r.container.textContent).toContain("go");
      r.unmount();
    }
  });
  test("a param bound to a number or boolean is no link, as a literal one is not; a bound string links", () => {
    const props = { label: "go", route: "/items/{id}", params: [{ name: "id", value: { "@path": "/v" } }] };
    for (const v of [123, true, null]) {
      const r = render(<Surfaces messages={SHAPES["top-level"](component(link, props), { v })} />);
      expect(r.container.querySelector("a, [href]"), JSON.stringify(v)).toBeNull();
      expect(r.container.textContent).toContain("go");
      r.unmount();
    }
    const ok = render(<Surfaces messages={SHAPES["top-level"](component(link, props), { v: "123" })} />);
    expect(ok.container.querySelector("a")!.getAttribute("href")).toBe("#/items/123");
    ok.unmount();
  });
});

test("a function call inside Link params leaves the label and every sibling, in every message shape", () => {
  const bad: Json[] = [
    { "@call": "" },
    { "@call": "nope", args: {} },
    [{ name: "id", value: { "@call": "" } }],
    [{ valueOf: {} }],
    [{ name: "id", value: "x", toString: {} }],
    [{ name: "id", value: { valueOf: {} } }],
    [{ name: "id", value: { "@call": "nope" } }, { "@call": "" }],
    { nested: [{ "@call": "" }] },
  ];
  for (const [shapeName, shape] of Object.entries(SHAPES)) {
    for (const params of bad) {
      const messages = shape(
        [
          { id: "root", component: "Column", children: ["t", "l"] },
          { id: "t", component: "Text", text: "sibling" },
          { id: "l", component: "Link", label: "go", route: "/overview", params },
        ],
        {},
      );
      const r = render(<Surfaces messages={messages} />);
      const where = `${shapeName} ${JSON.stringify(params)}`;
      expect(r.container.textContent, where).toContain("sibling");
      expect(r.container.textContent, where).toContain("go");
      expect(r.container.querySelector("a, [href]"), where).toBeNull();
      r.unmount();
    }
  }
});

function deepCall(n: number): Json {
  let v: Json = { "@call": "nope" };
  for (let i = 0; i < n; i++) v = { a: v };
  return v;
}

test("an unknown reserved key, a deep call or an unused binding in Link params keeps the fallback and siblings", () => {
  const bad: Json[] = [
    [{ name: "id", value: { "@bogus": 1 } }],
    { "@bogus": 1 },
    deepCall(100),
    [{ name: "id", value: deepCall(100) }],
    [{ name: "unused", value: { "@path": "/constructor" } }],
    [{ name: "unused", value: { "@path": "/__proto__" } }],
  ];
  for (const [shapeName, shape] of Object.entries(SHAPES)) {
    for (const params of bad) {
      const messages = shape(
        [
          { id: "root", component: "Column", children: ["t", "l"] },
          { id: "t", component: "Text", text: "sibling" },
          { id: "l", component: "Link", label: "go", route: "/overview", params },
        ],
        {},
      );
      const r = render(<Surfaces messages={messages} />);
      const where = `${shapeName} ${JSON.stringify(params).slice(0, 60)}`;
      expect(r.container.textContent, where).toContain("sibling");
      expect(r.container.textContent, where).toContain("go");
      expect(r.container.querySelector("a, [href]"), where).toBeNull();
      r.unmount();
    }
  }
});

test("a data record shaped like a Link keeps its keys in the data model", () => {
  const messages = SHAPES["top-level"](
    [
      { id: "root", component: "Text", text: { "@path": "/record/params/@call" } },
    ],
    { record: { component: "Link", params: { "@call": "literal-kept" } } },
  );
  const r = render(<Surfaces messages={messages} />);
  expect(r.container.textContent).toContain("literal-kept");
});

test("an http url beside a data-bound unknown route is text, not a link", () => {
  const link = REGISTRY.find((e) => e.name === "Link")!;
  const messages = SHAPES["top-level"](
    component(link, { label: "go", url: "https://example.com", route: { "@path": "/r" } }),
    { r: "/nowhere" },
  );
  const r = render(<Surfaces messages={messages} />);
  expect(r.container.querySelector("a, [href]")).toBeNull();
  expect(r.container.textContent).toContain("/nowhere");
});

test("a route binding that resolves to nothing, an empty string or an object leaves the url as text", () => {
  const link = REGISTRY.find((e) => e.name === "Link")!;
  for (const model of [{}, { r: "" }, { r: { a: 1 } }]) {
    const messages = SHAPES["top-level"](
      component(link, { label: "go", url: "https://example.com", route: { "@path": "/r" } }),
      model,
    );
    const r = render(<Surfaces messages={messages} />);
    expect(r.container.querySelector("a, [href]"), JSON.stringify(model)).toBeNull();
    expect(r.container.textContent).toContain("https://example.com");
    r.unmount();
  }
});

test("a rejected param leaves its valid siblings on the surface", () => {
  const link = REGISTRY.find((e) => e.name === "Link")!;
  const messages = SHAPES["top-level"](
    [
      { id: "root", component: "Column", children: ["t", "l"] },
      { id: "t", component: "Text", text: "sibling" },
      { id: "l", component: "Link", label: "go", route: "/overview", params: [{ name: "id" }] },
    ],
    {},
  );
  void link;
  const r = render(<Surfaces messages={messages} />);
  expect(r.container.textContent).toContain("sibling");
  expect(r.container.textContent).toContain("go");
  expect(r.container.querySelector("a")).toBeNull();
});

describe("the shipped App", () => {
  test("renders its overview through the catalog", async () => {
    const { Overview } = await import("../shell/Overview");
    const { container } = render(
      <Overview session={{ workspace_id: "<b>w</b>@here", role: "operator", project_id: null, expires_at: "" }} />,
    );
    expect(container.textContent).toContain("<b>w</b>@here");
    expect(container.querySelector("b")).toBeNull();
  });
});

// A malformed Link param (null, a scalar, a list) renders the Link's literal fallback and never
// makes the processor discard the surface: the valid sibling still shows.
describe("a rejected Link param does not blank the surface", () => {
  for (const [shapeName, shape] of Object.entries(SHAPES)) {
    test.each([null, 1, "s", true, [], {}, { name: "id" }])(`${shapeName}: %j`, (junk) => {
      const comps = [
        { id: "root", component: "Column", children: ["bad", "ok"] },
        { id: "bad", component: "Link", label: "bad link", route: "/overview", params: [junk] },
        { id: "ok", component: "Text", text: "sibling" },
      ];
      const { container } = render(<Surfaces messages={shape(comps, {})} />);
      expect(container.textContent).toContain("sibling");
      expect(container.textContent).toContain("bad link");
      expect(container.querySelector("a")).toBeNull();
    });
  }
});

// A malformed `params` container (an object, a string, a number) is the same: the Link falls back to
// its literal text and every valid sibling still renders, in all four message forms.
describe("a malformed Link params container does not blank the surface", () => {
  for (const [shapeName, shape] of Object.entries(SHAPES)) {
    test.each([{ a: "1" }, { name: "id", value: "1" }, "s", 1, true, null])(`${shapeName}: %j`, (junk) => {
      const comps = [
        { id: "root", component: "Column", children: ["bad", "ok"] },
        { id: "bad", component: "Link", label: "bad link", route: "/overview", params: junk },
        { id: "ok", component: "Text", text: "sibling" },
      ];
      const { container } = render(<Surfaces messages={shape(comps, {})} />);
      expect(container.textContent).toContain("sibling");
      expect(container.textContent).toContain("bad link");
      expect(container.querySelector("a")).toBeNull();
    });
  }
});

// The rejected parameter text is shown, not dropped, whichever message form carried it.
describe("a rejected Link params value is visible as literal text", () => {
  const cases: [string, unknown, string][] = [
    ["object container", { a: "REJ-OBJ<b>" }, "REJ-OBJ<b>"],
    ["colliding keys", { "@note": "first-literal", "x-note": "second-literal" }, "first-literal"],
    ["colliding keys (second)", { "@note": "first-literal", "x-note": "second-literal" }, "second-literal"],
    ["scalar container", "REJ-STR", "REJ-STR"],
    ["scalar entry", ["REJ-ENT@here"], "REJ-ENT@here"],
    ["numeric entry", [7123], "7123"],
  ];
  for (const [shapeName, shape] of Object.entries(SHAPES)) {
    test.each(cases)(`${shapeName}: %s`, (_n, params, shown) => {
      const comps = [
        { id: "root", component: "Column", children: ["bad", "ok"] },
        { id: "bad", component: "Link", label: "bad link", route: "/overview", params },
        { id: "ok", component: "Text", text: "sibling" },
      ];
      const { container } = render(<Surfaces messages={shape(comps, {})} />);
      expect(container.textContent).toContain("sibling");
      expect(container.textContent).toContain(shown);
      expect(container.querySelector("a")).toBeNull();
      expect(container.querySelector("b")).toBeNull();
    });
  }
});

test("a normalized update to an existing Link without `component` keeps the fallback and siblings", () => {
  const base = [
    { id: "root", component: "Column", children: ["t", "l"] },
    { id: "t", component: "Text", text: "sibling" },
    { id: "l", component: "Link", label: "go", route: "/overview" },
  ];
  const messages = [
    { type: "createSurface", surfaceId: "s", catalogId: CATALOG_ID },
    { type: "updateComponents", surfaceId: "s", components: base },
    { type: "updateComponents", surfaceId: "s", components: [{ id: "l", label: "go", route: "/overview", params: [{ name: "id", value: { "@bogus": 1 } }] }] },
  ];
  const r = render(<Surfaces messages={messages} />);
  expect(r.container.textContent).toContain("sibling");
  expect(r.container.textContent).toContain("go");
  expect(r.container.querySelector("a, [href]")).toBeNull();
  r.unmount();
});

test("a Link beyond the walk's depth, in nested batches, keeps the fallback and siblings", () => {
  let inner: unknown = {
    version: V,
    updateComponents: {
      surfaceId: "s",
      components: [
        { id: "root", component: "Column", children: ["t", "l"] },
        { id: "t", component: "Text", text: "sibling" },
        { id: "l", component: "Link", label: "go", route: "/overview", params: [{ name: "id", value: { "@bogus": 1 } }] },
      ],
    },
  };
  for (let i = 0; i < 100; i++) inner = { version: V, messages: [inner] };
  const messages = [{ version: V, createSurface: { surfaceId: "s", catalogId: CATALOG_ID } }, inner];
  const r = render(<Surfaces messages={messages} />);
  expect(r.container.textContent).toContain("sibling");
  r.unmount();
});

test("a binding to /constructor renders nothing from it and keeps every sibling, in every shape", () => {
  for (const [shapeName, shape] of Object.entries(SHAPES)) {
    const messages = shape(
      [
        { id: "root", component: "Column", children: ["t", "u", "l"] },
        { id: "t", component: "Text", text: "sibling" },
        { id: "u", component: "Text", text: { "@path": "/constructor" }, "@accessibility": { label: { "@path": "/constructor" } } },
        { id: "l", component: "Link", label: "go", route: { "@path": "/constructor" } },
      ],
      {},
    );
    const r = render(<Surfaces messages={messages} />);
    expect(r.container.textContent, shapeName).toContain("sibling");
    expect(r.container.textContent, shapeName).toContain("go");
    expect(r.container.querySelector("a, [href], [aria-label]"), shapeName).toBeNull();
    r.unmount();
  }
});

// Table cells: hostile row values in every column kind (text, link, state, count, age) are text,
// checked per kind, and each cell's DOM structure equals that of a benign value's.
describe("Table cells", () => {
  const entry = REGISTRY.find((e) => e.name === "Table")!;
  const KINDS = ["text", "link", "state", "count", "age"];
  // Tags and attribute names of an element tree, with every text node dropped.
  const skeleton = (el: Element): string =>
    `<${el.tagName.toLowerCase()} ${el.getAttributeNames().sort().join(",")}>${Array.from(el.children).map(skeleton).join("")}</>`;
  const cellOf = (shape: (typeof SHAPES)[string], kind: string, value: string) => {
    const props = {
      columns: [{ key: "v", header: "head", kind }],
      rows: { "@path": "/rows" },
      route: "/overview/{id}",
      linkFields: [{ name: "id", field: "v" }],
    };
    const r = show(shape(component(entry, props), { rows: [{ v: value }] }));
    const td = r.container.querySelector("tbody td")!;
    return { r, td };
  };
  for (const kind of KINDS)
    test.each(HOSTILE)(`${kind}: %s`, (h) => {
      for (const [shapeName, shape] of Object.entries(SHAPES)) {
        const base = cellOf(shape, kind, "benign");
        const baseSkeleton = skeleton(base.td);
        cleanup();
        const { td } = cellOf(shape, kind, h);
        expect(td.textContent, `${shapeName} ${kind} text`).toBe(h);
        expect(textNodes(td).filter((t) => t === h), shapeName).toHaveLength(1);
        expect(skeleton(td), `${shapeName} ${kind} structure`).toBe(baseSkeleton);
        for (const el of Array.from(td.querySelectorAll("*")))
          for (const a of Array.from(el.attributes)) expect(a.name === "href" ? a.value.startsWith("#/overview/") : !a.value.includes(h), shapeName).toBe(true);
        cleanup();
      }
    });
});
