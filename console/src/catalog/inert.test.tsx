// Every Text and Url prop of every registered component renders hostile strings as literal text:
// no element, attribute or link is created from them (CP-GENUI-EXPORT). Iterates REGISTRY, so a
// new component is covered without editing this file.
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, test } from "vitest";
import schema from "../../../spec/console-catalog.schema.json";
import { CATALOG_ID, REGISTRY, type RegistryEntry } from "./registry";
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
const ALLOWED_TAGS = new Set(["div", "span", "p", "h2", "h3", "h4"]);

function assertInert(container: HTMLElement, hostile: string, allowLink = false) {
  for (const el of Array.from(container.querySelectorAll("*"))) {
    const tag = el.tagName.toLowerCase();
    if (tag.startsWith("a2ui-")) {
      // The library's host elements: only its own attributes, none carrying model text.
    } else if (tag === "a" && allowLink) {
      // The Link's own benign base route, whose href holds none of the hostile text.
      expect(el.getAttribute("href")).toBe(BENIGN_HREF);
      expect(Array.from(el.attributes).map((a) => a.name)).toEqual(["href", "class"]);
    } else {
      expect(ALLOWED_TAGS.has(tag), `unexpected <${tag}> for ${hostile}`).toBe(true);
    }
    for (const attr of Array.from(el.attributes)) {
      expect(attr.value.includes("alert(1)") || attr.value.includes("onerror"), `${attr.name} on <${tag}>`).toBe(false);
      expect(attr.name.startsWith("on")).toBe(false);
    }
  }
  expect(container.querySelector("img, script, b, strong, em, code, [src]")).toBeNull();
  if (!allowLink) expect(container.querySelector("a, [href]")).toBeNull();
}

describe.each(REGISTRY)("$name", (entry) => {
  const text = entry.textProps.map((p) => ({ prop: p, via: "literal" as const }));
  const bound = entry.textProps.map((p) => ({ prop: p, via: "path" as const }));
  const urls = entry.urlProps.map((p) => ({ prop: p, via: "literal" as const }));
  const urlsBound = entry.urlProps.map((p) => ({ prop: p, via: "path" as const }));

  for (const { prop, via } of [...text, ...bound, ...urls, ...urlsBound]) {
    test.each(HOSTILE)(`${prop} (${via}) %s`, (h) => {
      const value = via === "literal" ? h : { "@path": "/h" };
      const base = { ...entry.base };
      // A hostile route with the benign params; a hostile Url alone.
      const { container } = render(<Surfaces messages={surface(entry, { ...base, [prop]: value }, { h })} />);
      assertInert(container, h, prop === "label");
      if (prop !== "route" && !entry.urlProps.includes(prop)) {
        expect(container.textContent).toContain(h);
      } else if (prop === "url" || prop === "route") {
        // Link falls back to its label; a hostile url shows as the label text.
        expect(container.querySelector("a")).toBeNull();
      }
    });
  }

  for (const prop of entry.paramProps) {
    for (const via of ["literal", "path"] as const) {
      test.each(HOSTILE)(`params.${prop} (${via}) %s`, (h) => {
        const value = via === "literal" ? h : { "@path": "/h" };
        const { container } = render(
          <Surfaces messages={surface(entry, { ...entry.base, params: [{ name: "id", [prop]: value }] }, { h })} />,
        );
        assertInert(container, h);
        expect(container.textContent).toContain(entry.base.label);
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
