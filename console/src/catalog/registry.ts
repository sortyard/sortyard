// The console's catalog registry (SY-DEC-023): every component here is declared in
// spec/console-catalog.schema.json (tests/test_console_catalog.py checks both ways), and the
// only catalog a MessageProcessor gets. The A2UI basic catalog is never registered.
// inert.test.tsx iterates REGISTRY (and takes each one's Text and Url props from the schema), so a
// new entry is covered by the hostile-string test without editing it.
import type { ReactComponentImplementation } from "@a2ui/react";
import { Catalog } from "@a2ui/web_core";
import { BadgeComponent, Board, Chart, CardComponent, Column, Heading, Link, Row, Stat, Table, TextComponent, Timeline } from "./components";

export const CATALOG_ID = "https://sortyard.ai/spec/console-catalog.schema.json";

export interface RegistryEntry {
  name: string;
  /** Which prop holds child component ids; the tests fill it. */
  childProp?: "children" | "child";
  /** Valid, harmless values for the props not under test. */
  base: Record<string, unknown>;
  impl: ReactComponentImplementation;
}

export const REGISTRY: RegistryEntry[] = [
  { name: "Column", childProp: "children", base: {}, impl: Column as never },
  { name: "Row", childProp: "children", base: {}, impl: Row as never },
  { name: "Card", childProp: "child", base: {}, impl: CardComponent as never },
  { name: "Heading", base: { text: "Heading" }, impl: Heading as never },
  { name: "Text", base: { text: "Text" }, impl: TextComponent as never },
  { name: "Stat", base: { label: "Label", value: "1" }, impl: Stat as never },
  { name: "Badge", base: { text: "Badge", tone: "neutral" }, impl: BadgeComponent as never },
  { name: "Chart", base: { kind: "bar", data: { "@path": "/rows" }, x: "a", y: "b", label: "Series" }, impl: Chart as never },
  {
    name: "Table",
    base: { columns: [{ key: "name", header: "Name", kind: "text" }], rows: { "@path": "/rows" } },
    impl: Table as never,
  },
  { name: "Board", base: { items: [], group_by: "state", route: "/overview" }, impl: Board as never },
  { name: "Link", base: { label: "Link", route: "/overview" }, impl: Link as never },
  { name: "Timeline", base: { entries: [] }, impl: Timeline as never },
];

/** The only catalog the console gives a MessageProcessor. No functions: a surface can call none. */
export const catalog = new Catalog<ReactComponentImplementation>(CATALOG_ID, "1.0", REGISTRY.map((e) => e.impl), []);
