// Every Text and Url prop of every registered component renders hostile strings as literal text:
// no element, attribute or link is created from them (CP-GENUI-EXPORT). Iterates REGISTRY, so a
// new component is covered without editing this file.
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, test } from "vitest";
import schema from "../../../spec/console-catalog.schema.json";
import { CATALOG_ID, REGISTRY, catalog, type RegistryEntry } from "./registry";
import { Surfaces } from "./Surfaces";
import { routeHref, safeHttpUrl } from "./text";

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

type Msg = Record<string, unknown>;

function surface(entry: RegistryEntry, props: Record<string, unknown>, data?: Record<string, unknown>): Msg[] {
  const components: Msg[] = [{ id: "root", component: entry.name, ...props }];
  const msgs: Msg[] = [
    { version: "1.0", createSurface: { surfaceId: "s", catalogId: CATALOG_ID } },
    { version: "1.0", updateComponents: { surfaceId: "s", components } },
  ];
  if (entry.childProp) {
    components.push({ id: "kid", component: "Text", text: "kid" });
    components[0][entry.childProp] = entry.childProp === "child" ? "kid" : ["kid"];
  }
  if (data) msgs.push({ version: "1.0", updateDataModel: { surfaceId: "s", path: "/", value: data } });
  return msgs;
}

const BENIGN_HREF = "#/p/x1";
const ALLOWED_TAGS = new Set(["div", "span", "p", "h2", "h3", "h4", "a"]);

// Every element, with every attribute and value, must match the same surface rendered with a
// benign value in place of the hostile one: the hostile string adds no element or attribute.
function shape(container: HTMLElement): string[] {
  return Array.from(container.querySelectorAll("*")).map(
    (el) =>
      el.tagName.toLowerCase() +
      "[" +
      Array.from(el.attributes)
        .map((a) => `${a.name}=${a.value}`)
        .sort()
        .join(";") +
      "]",
  );
}

function assertInert(container: HTMLElement, hostile: string, baseline: string[], allowLink = false) {
  expect(shape(container), `elements for ${hostile}`).toEqual(baseline);
  for (const el of Array.from(container.querySelectorAll("*"))) {
    const tag = el.tagName.toLowerCase();
    if (tag.startsWith("a2ui-")) {
      // The library's host elements: only its own attributes, none carrying model text.
    } else if (tag === "a") {
      expect(allowLink, `unexpected link for ${hostile}`).toBe(true);
      // The Link's own benign base route, whose href holds none of the hostile text.
      expect(el.getAttribute("href")).toBe(BENIGN_HREF);
      expect(Array.from(el.attributes).map((a) => a.name)).toEqual(["href", "class"]);
    } else {
      expect(ALLOWED_TAGS.has(tag), `unexpected <${tag}> for ${hostile}`).toBe(true);
    }
    for (const attr of Array.from(el.attributes)) {
      expect(attr.value.includes(hostile), `${attr.name} on <${tag}> holds ${hostile}`).toBe(false);
      expect(attr.name.startsWith("on")).toBe(false);
    }
  }
  expect(container.querySelector("img, script, b, strong, em, code, [src]")).toBeNull();
  if (!allowLink) expect(container.querySelector("a, [href]")).toBeNull();
  // The hostile characters are present, verbatim, in a text node.
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  let found = false;
  for (let n = walker.nextNode(); n; n = walker.nextNode()) if ((n.nodeValue ?? "").includes(hostile)) found = true;
  expect(found, `${hostile} is not literal text`).toBe(true);
}

function baselineShape(entry: RegistryEntry, props: Record<string, unknown>, data: Record<string, unknown>): string[] {
  const { container, unmount } = render(<Surfaces messages={surface(entry, props, data)} />);
  const s = shape(container);
  unmount();
  return s;
}

describe.each(REGISTRY)("$name", (entry) => {
  const props = [...entry.textProps, ...entry.urlProps];
  const cases = props.flatMap((prop) => (["literal", "path"] as const).map((via) => ({ prop, via })));

  for (const { prop, via } of cases) {
    test.each(HOSTILE)(`${prop} (${via}) %s`, (h) => {
      const value = via === "literal" ? h : { "@path": "/h" };
      const baseline = baselineShape(entry, { ...entry.base, [prop]: "ok" }, { h });
      const { container } = render(<Surfaces messages={surface(entry, { ...entry.base, [prop]: value }, { h })} />);
      // Only a hostile label keeps the Link's benign route as its link.
      assertInert(container, h, baseline, entry.name === "Link" && prop === "label");
      if (prop === "url" || prop === "route") expect(container.querySelector("a")).toBeNull();
    });
  }

  for (const prop of entry.paramProps) {
    for (const via of ["literal", "path"] as const) {
      test.each(HOSTILE)(`params.${prop} (${via}) %s`, (h) => {
        const value = via === "literal" ? h : { "@path": "/h" };
        const baseline = baselineShape(
          entry,
          { ...entry.base, params: [{ name: "id", [prop]: "not a segment" }] },
          { h },
        );
        const { container } = render(
          <Surfaces messages={surface(entry, { ...entry.base, params: [{ name: "id", [prop]: value }] }, { h })} />,
        );
        assertInert(container, h, baseline);
        expect(container.textContent).toContain(entry.base.label);
        expect(container.querySelector("a")).toBeNull();
      });
    }
  }

  test("renders with benign props", () => {
    const { container } = render(<Surfaces messages={surface(entry, entry.base)} />);
    expect(container.textContent).not.toBe(null);
    expect(container.querySelector("script")).toBeNull();
  });
});

describe("Url and route", () => {
  test("http and https become links; anything else is text", () => {
    expect(safeHttpUrl("https://example.com/a?b=1")).toBe("https://example.com/a?b=1");
    expect(safeHttpUrl("http://example.com")).toBe("http://example.com/");
    for (const bad of ["javascript:alert(1)", "data:text/html,x", "ftp://x.y", "//x.y", "https:", " https://x.y", "https://x.y/ a", "https://x.y\\@evil", "", "<script>"]) {
      expect(safeHttpUrl(bad), bad).toBeNull();
    }
  });

  test("a Link url renders a safe anchor for https and text for javascript:", () => {
    const entry = REGISTRY.find((e) => e.name === "Link")!;
    const ok = render(<Surfaces messages={surface(entry, { label: "go", url: "https://example.com" })} />);
    const a = ok.container.querySelector("a")!;
    expect(a.getAttribute("href")).toBe("https://example.com/");
    expect(a.getAttribute("rel")).toBe("noopener noreferrer");
    ok.unmount();
    const bad = render(<Surfaces messages={surface(entry, { label: "go", url: "javascript:alert(1)" })} />);
    expect(bad.container.querySelector("a")).toBeNull();
  });

  test("a Link route renders an internal anchor with encoded params", () => {
    expect(routeHref("/p/{id}", [{ name: "id", value: "x1" }])).toBe("#/p/x1");
    expect(routeHref("/p/{id}", [{ name: "id", value: "a/b" }])).toBeNull();
    expect(routeHref("/p/{id}", [])).toBeNull();
    expect(routeHref("javascript:alert(1)", [])).toBeNull();
    expect(routeHref("//evil.example", [])).toBeNull();
    expect(routeHref("/a/../b", [])).toBeNull();
  });
});

describe("findings", () => {
  const link = REGISTRY.find((e) => e.name === "Link")!;
  test("an internal Link shows a hostile param its template does not use", () => {
    const { container } = render(
      <Surfaces messages={surface(link, { label: "go", route: "/p/{id}", params: [{ name: "id", value: "x1" }, { name: "extra", value: "@here" }] })} />,
    );
    expect(container.querySelector("a")!.getAttribute("href")).toBe("#/p/x1");
    expect(container.textContent).toContain("@here");
  });
  test("@accessibility, which the schema rejects, is refused so no aria-label carries model text", () => {
    const text = REGISTRY.find((e) => e.name === "Text")!;
    expect(() =>
      render(<Surfaces messages={surface(text, { text: "a", "@accessibility": { label: "@here" } })} />),
    ).toThrow(/@accessibility/);
  });
  test("empty child ids and data-bound child lists are refused", () => {
    const column = REGISTRY.find((e) => e.name === "Column")!;
    for (const children of [[""], { componentId: "kid", path: "/items" }]) {
      const msgs = surface(column, {});
      (msgs[1] as any).updateComponents.components[0].children = children; // eslint-disable-line @typescript-eslint/no-explicit-any
      expect(() => render(<Surfaces messages={msgs} />)).toThrow();
    }
  });
});

describe("registry and schema", () => {
  const defs = schema.$defs as Record<string, { properties?: Record<string, { $ref?: string }> }>;
  test("each entry's Text and Url props are exactly the schema's", () => {
    for (const e of REGISTRY) {
      const props = defs[e.name].properties!;
      const of = (ref: string) => Object.keys(props).filter((k) => props[k].$ref === ref);
      expect(e.textProps.slice().sort(), e.name).toEqual(of("#/$defs/TextValue").sort());
      expect(e.urlProps.slice().sort(), e.name).toEqual(of("#/$defs/UrlValue").sort());
    }
  });
  test("the components passed to the Catalog are the schema's, by name and by props", () => {
    const oneOf = (schema.oneOf as { $ref: string }[]).map((b) => b.$ref.replace("#/$defs/", ""));
    expect([...catalog.components.keys()].sort()).toEqual(oneOf.slice().sort());
    for (const [name, impl] of catalog.components) {
      expect(impl.name).toBe(name);
      const props = Object.keys(defs[name].properties!).filter((k) => k !== "id" && k !== "component");
      expect(Object.keys((impl.schema as unknown as { shape: object }).shape).sort(), name).toEqual(props.sort());
    }
  });
  test("a Link param name the schema's pattern rejects is rejected at run time", () => {
    const entry = REGISTRY.find((e) => e.name === "Link")!;
    expect(() =>
      render(
        <Surfaces messages={surface(entry, { label: "go", route: "/p/{id}", params: [{ name: "dash-name", value: "x1" }] })} />,
      ),
    ).toThrow(/params\.0\.name/);
  });
  test("an unregistered component is refused, so the basic catalog's Text is unreachable", () => {
    const entry = REGISTRY[0];
    const { container } = render(
      <Surfaces
        messages={[
          { version: "1.0", createSurface: { surfaceId: "u", catalogId: CATALOG_ID } },
          { version: "1.0", updateComponents: { surfaceId: "u", components: [{ id: "root", component: "Button", child: "x" }] } },
        ]}
      />,
    );
    void entry;
    expect(container.querySelector("button")).toBeNull();
  });
});

describe("the shipped App", () => {
  test("renders an A2UI surface from the catalog", async () => {
    const { Overview } = await import("../shell/Overview");
    const { container } = render(<Overview session={{ workspace_id: "<b>w</b>@here", role: "operator", project_id: null, expires_at: "" }} />);
    expect(container.textContent).toContain("<b>w</b>@here");
    expect(container.querySelector("b")).toBeNull();
  });
});

describe("findings (round 2)", () => {
  const link = REGISTRY.find((e) => e.name === "Link")!;
  test("@accessibility inline in createSurface is refused", () => {
    const msgs = surface(REGISTRY.find((e) => e.name === "Text")!, {});
    (msgs[0] as any).createSurface.components = [{ id: "root", component: "Text", text: "a", "@accessibility": { label: "@here" } }]; // eslint-disable-line @typescript-eslint/no-explicit-any
    expect(() => render(<Surfaces messages={msgs} />)).toThrow(/@accessibility/);
  });
  test("a repeated route param keeps the shadowed value as text", () => {
    const { container } = render(
      <Surfaces messages={surface(link, { label: "go", route: "/p/{id}", params: [{ name: "id", value: "@here" }, { name: "id", value: "x1" }] })} />,
    );
    expect(container.textContent).toContain("@here");
  });
  test("a lone surrogate param does not throw", () => {
    expect(routeHref("/p/{id}", [{ name: "id", value: "\ud800" }])).toBeNull();
  });
  test("a malformed hash does not crash the shell", async () => {
    const { Shell } = await import("../shell/Shell");
    window.location.hash = "#/%";
    const { container } = render(<Shell session={{ workspace_id: "w", role: "operator", project_id: null, expires_at: "" }} onSignOut={() => {}} />);
    expect(container.textContent).toContain("Sortyard");
    window.location.hash = "";
  });
});
