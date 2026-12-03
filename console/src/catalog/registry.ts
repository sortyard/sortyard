// The console's catalog registry (SY-DEC-023): every component here is declared in
// spec/console-catalog.schema.json (tests/test_console_catalog.py checks both ways), and the
// only catalog a MessageProcessor gets. The A2UI basic catalog is never registered.
// inert.test.tsx iterates REGISTRY, so a new entry is covered by the hostile-string test.
import type { ReactComponentImplementation } from "@a2ui/react";
import { Catalog } from "@a2ui/web_core";
import { BadgeComponent, CardComponent, Column, Heading, Link, Row, Stat, TextComponent } from "./components";

export const CATALOG_ID = "https://sortyard.ai/spec/console-catalog.schema.json";

export interface RegistryEntry {
  name: string;
  /** Props of the schema's TextValue type (a literal string or a data-model path). */
  textProps: string[];
  /** Props of the schema's UrlValue type. */
  urlProps: string[];
  /** TextValue props inside each item of the `params` list of `{name, value}` (Link). */
  paramProps: string[];
  /** Which prop holds child component ids; the tests fill it. */
  childProp?: "children" | "child";
  /** Valid, harmless values for the props not under test. */
  base: Record<string, unknown>;
  impl: ReactComponentImplementation;
}

export const REGISTRY: RegistryEntry[] = [
  { name: "Column", textProps: [], urlProps: [], paramProps: [], childProp: "children", base: {}, impl: Column },
  { name: "Row", textProps: [], urlProps: [], paramProps: [], childProp: "children", base: {}, impl: Row },
  { name: "Card", textProps: [], urlProps: [], paramProps: [], childProp: "child", base: {}, impl: CardComponent },
  { name: "Heading", textProps: ["text"], urlProps: [], paramProps: [], base: { text: "Heading" }, impl: Heading },
  { name: "Text", textProps: ["text"], urlProps: [], paramProps: [], base: { text: "Text" }, impl: TextComponent },
  {
    name: "Stat",
    textProps: ["label", "value", "delta"],
    urlProps: [],
    paramProps: [],
    base: { label: "Label", value: "1" },
    impl: Stat,
  },
  { name: "Badge", textProps: ["text"], urlProps: [], paramProps: [], base: { text: "Badge", tone: "neutral" }, impl: BadgeComponent },
  {
    name: "Link",
    textProps: ["label", "route"],
    urlProps: ["url"],
    paramProps: ["value"],
    base: { label: "Link", route: "/p/{id}", params: [{ name: "id", value: "x1" }] },
    impl: Link,
  },
];

/** The only catalog the console gives a MessageProcessor. No functions: a surface can call none. */
export const catalog = new Catalog<ReactComponentImplementation>(CATALOG_ID, "1.0", REGISTRY.map((e) => e.impl), []);
