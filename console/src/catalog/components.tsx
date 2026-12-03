// The implementations of Sortyard's catalog components (spec/console-catalog.schema.json).
//
// The catalog is enforced where the renderer reads, not on wire shapes (SY-DEC-023): a component
// renders only from the props its schema declares, picked by name out of what the library
// resolved, and the element that hosts it is a plain element that never reads the node's other
// props. So no mixin or undeclared prop (`@accessibility`, `aria-*`, a handler) reaches the DOM,
// whatever message shape carried it (top-level, inline createSurface, nested batch, normalized
// operations). Every model-written string is a Text prop rendered through <InertText>; a URL is a
// Url prop rendered through safeHttpUrl; neither passes through markdown or a raw-HTML sink.
import { createComponentImplementation } from "@a2ui/react";
import { useMemo, useState, type ReactNode } from "react";
import { z } from "zod";
import { $defs } from "../../../spec/console-catalog.schema.json";
import { Badge } from "../components/ui/badge";
import { Card } from "../components/ui/card";
import { Table as UiTable, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { InertText, isRowRoute, literal, ROUTES, routeHref, safeHttpUrl } from "./text";

// The schema's constraints, read from it (spec/console-catalog.schema.json is the one source);
// schema.test.ts runs a table of valid and invalid components through this and the schema.
const ID = new RegExp($defs.ComponentId.pattern, "u");
const PARAM_NAME = new RegExp($defs.Link.properties.params.items.properties.name.pattern);
export const TONES = $defs.Tone.enum;
const LEVELS = $defs.Heading.properties.level.enum;

const BINDING_PATH = new RegExp($defs.PathBinding.properties["@path"].pattern, "u");
const path = z.object({ "@path": z.string().regex(BINDING_PATH) }).strict();
const Text = z.union([z.string(), path]);
const Url = Text;
const FIELD = new RegExp($defs.Table.properties.linkFields.items.properties.name.pattern);
const KEY = z.string().min(1).refine((k) => k !== "__proto__"); // any JSON key but the one the schema refuses
export const KINDS: string[] = $defs.Table.properties.columns.items.properties.kind.enum;
const ChildId = z.string().regex(ID);
const Id = ChildId;

type Shape = Record<string, z.ZodTypeAny>;
const strict = (shape: Shape) => z.object({ id: Id, component: z.string(), ...shape }).strict();

// An item as the API lists it (getProjectQueue): a field other than id and title may be null, and
// the fields a card does not show (milestone_id, risk_tier, limit, ...) are allowed and not read.
const BoardItem = z
  .object({
    id: Text,
    title: Text,
    owner: Text.nullable().optional(),
    state: Text.nullable(),
    state_kind: Text.nullable().optional(),
    age_seconds: z.union([z.number().int().min(0), path]).nullable().optional(),
    reason: Text.nullable().optional(),
    blocked_by: z.union([z.array(Text), path]).nullable().optional(),
  })
  .passthrough();

/** The full validators: every constraint of the schema, on the raw component as sent. */
const VALID: Record<string, z.ZodTypeAny> = {
  Column: strict({ children: z.array(ChildId) }),
  Row: strict({ children: z.array(ChildId) }),
  Card: strict({ child: ChildId }),
  Heading: strict({ text: Text, level: z.number().refine((n) => LEVELS.includes(n)).optional() }),
  Text: strict({ text: Text }),
  Stat: strict({ label: Text, value: Text, delta: Text.optional() }),
  Badge: strict({ text: Text, tone: z.enum(TONES as [string, ...string[]]).optional() }),
  Table: strict({
    columns: z.array(z.object({ key: KEY, header: Text, kind: z.enum(KINDS as [string, ...string[]]) }).strict()),
    rows: path,
    empty: Text.optional(),
    route: z.string().optional(),
    linkFields: z
      .array(z.object({ name: z.string().regex(FIELD), field: KEY }).strict())
      .refine((ps) => new Set(ps.map((p) => p.name)).size === ps.length)
      .optional(),
  }),
  Board: strict({
    items: z.union([z.array(BoardItem), path]),
    group_by: z.enum(["state", "state_kind"]),
    columns: z.array(z.object({ value: Text, title: Text.optional() }).strict()).optional(),
    route: Text.optional(),
    id_param: z.string().regex(PARAM_NAME).optional(),
  }),
  Link: strict({
    label: Text,
    // A route is checked where it is resolved (text.tsx routeHref): a path may supply it.
    route: Text.optional(),
    params: z
      .array(z.object({ name: z.string().regex(PARAM_NAME), value: Text }).strict())
      .refine((ps) => new Set(ps.map((p) => p.name)).size === ps.length)
      .optional(),
    url: Url.optional(),
  }),
};

/** Whether a raw component (as sent) satisfies the schema's constraints for its type. */
export function isValidComponent(raw: unknown): boolean {
  const name = (raw as { component?: unknown } | null)?.component;
  const check = typeof name === "string" && Object.hasOwn(VALID, name) ? VALID[name] : undefined;
  if (!check || !check.safeParse(raw).success) return false;
  // The route list is the schema's: a literal route outside it is invalid; a path is resolved later.
  const route = (raw as { route?: unknown }).route;
  if (name === "Table") return typeof route !== "string" || isRowRoute(route);
  return (name !== "Link" && name !== "Board") || typeof route !== "string" || ROUTES.includes(route);
}

type Resolved = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
interface Rendering {
  props: Resolved;
  buildChild: (id: string) => ReactNode;
  context: { componentModel: { id: string; type: string; properties: unknown } };
}

// The element hosting a component: the library's own host would apply the node's `@accessibility`
// (an aria-label from model text) to the page; this one reads nothing from the node.
class PlainHost extends HTMLElement {
  node: unknown;
  connectedCallback() {
    this.style.display = "contents";
  }
}

/**
 * `bind` is the zod shape the library binds the declared props by (which are Text or Url, which
 * are child ids); it never rejects, so nothing a surface carries can make the processor throw.
 * `invalid` is what a component renders when its raw props fail the schema (nothing, by default).
 */
function define(
  name: string,
  bind: Shape,
  render: (p: Resolved, buildChild: Rendering["buildChild"], raw: Resolved) => ReactNode,
  invalid: (p: Resolved, buildChild: Rendering["buildChild"], raw: Resolved) => ReactNode = () => null,
) {
  const keys = Object.keys(bind);
  const impl = createComponentImplementation(
    { name, schema: z.object(bind).passthrough() } as never,
    (({ props, buildChild, context }: Rendering) => {
      // Only the declared props, by name: nothing else the node carries is read.
      const declared: Resolved = {};
      for (const k of keys) if (Object.hasOwn(props, k)) declared[k] = props[k];
      const model = context.componentModel;
      // Undeclared raw props are not read and not an error: only the declared ones are checked.
      const raw: Resolved = { id: model.id, component: model.type };
      for (const k of keys) if (Object.hasOwn(model.properties as object, k)) raw[k] = (model.properties as Resolved)[k];
      const rawOk = isValidComponent(raw);
      return rawOk ? render(declared, buildChild, raw) : invalid(declared, buildChild, raw);
    }) as never,
  );
  return { ...impl, tagName: `sortyard-console-${name.toLowerCase()}`, element: class extends PlainHost {} };
}

const ids = (v: unknown) => (Array.isArray(v) ? (v as string[]) : []);

export const Column = define("Column", { children: z.array(z.string()) }, (p, build) => (
  <div className="flex flex-col gap-3">{ids(p.children).map((c) => build(c))}</div>
));

export const Row = define("Row", { children: z.array(z.string()) }, (p, build) => (
  <div className="flex flex-row flex-wrap items-start gap-3">{ids(p.children).map((c) => build(c))}</div>
));

export const CardComponent = define("Card", { child: z.string() }, (p, build) => (
  <Card className="p-4">{typeof p.child === "string" ? build(p.child) : null}</Card>
));

export const Heading = define("Heading", { text: Text, level: z.number().optional() }, (p) => {
  const body = <InertText value={p.text} />;
  if (p.level === 1) return <h2 className="text-xl font-semibold">{body}</h2>;
  if (p.level === 3) return <h4 className="text-sm font-semibold">{body}</h4>;
  return <h3 className="text-base font-semibold">{body}</h3>;
});

export const TextComponent = define("Text", { text: Text }, (p) => (
  <p className="whitespace-pre-wrap break-words text-sm text-slate-700">
    <InertText value={p.text} />
  </p>
));

export const Stat = define("Stat", { label: Text, value: Text, delta: Text.optional() }, (p) => (
  <div className="flex flex-col gap-0.5">
    <span className="text-xs text-slate-500">
      <InertText value={p.label} />
    </span>
    <span className="break-words text-2xl font-semibold">
      <InertText value={p.value} />
    </span>
    {literal(p.delta) !== "" ? (
      <span className="break-words text-xs text-slate-600">
        <InertText value={p.delta} />
      </span>
    ) : null}
  </div>
));

const TONE_VARIANT = { neutral: "default", info: "outline", success: "default", warning: "default", danger: "destructive" } as const;
const TONE_CLASS: Record<string, string> = {
  neutral: "",
  info: "border-sky-200 bg-sky-50 text-sky-800",
  success: "border-emerald-200 bg-emerald-50 text-emerald-800",
  warning: "border-amber-200 bg-amber-50 text-amber-900",
  danger: "",
};

export const BadgeComponent = define("Badge", { text: Text, tone: z.string().optional() }, (p) => {
  const tone = TONES.includes(p.tone) ? (p.tone as keyof typeof TONE_VARIANT) : "neutral";
  return (
    <Badge variant={TONE_VARIANT[tone]} className={TONE_CLASS[tone]}>
      <InertText value={p.text} />
    </Badge>
  );
});

// A value shown as its own literal text node, after the label, when it could not be linked.
function Shown({ value }: { value: unknown }) {
  return literal(value) === "" ? null : (
    <>
      {" "}
      <span>
        <InertText value={value} />
      </span>
    </>
  );
}

const paramList = (v: unknown): { name: unknown; value: unknown }[] =>
  Array.isArray(v) ? v.filter((p): p is { name: unknown; value: unknown } => typeof p === "object" && p !== null) : [];

// Every scalar the model supplied under `params`, whatever shape carried it: entries' values, bare
// scalar entries, the scalar values of an object container, or a scalar container.
function paramTexts(v: unknown): unknown[] {
  const scalar = (x: unknown) => typeof x === "string" || typeof x === "number" || typeof x === "boolean";
  if (scalar(v)) return [v];
  if (Array.isArray(v)) {
    return v.flatMap((e) =>
      scalar(e) ? [e] : typeof e === "object" && e !== null && !Array.isArray(e) ? [(e as { value?: unknown }).value] : [],
    );
  }
  if (typeof v === "object" && v !== null) return Object.values(v).filter(scalar);
  return [];
}

// No link: nothing the model wrote is dropped; the label and every supplied url, route and param
// value are shown as literal text.
function plain(p: Resolved, skip: { url?: boolean; route?: boolean } = {}) {
  return (
    <span>
      <InertText value={p.label} />
      {skip.url ? null : <Shown value={p.url} />}
      {skip.route ? null : <Shown value={p.route} />}
      {paramTexts(p.params).map((q, i) => (
        <Shown key={i} value={q} />
      ))}
    </span>
  );
}

const LINK_BIND = {
  label: Text,
  route: Text.optional(),
  // `name` is checked in routeHref, not here: a non-string name must reach the literal fallback,
  // not make the processor discard the whole surface.
  // `value` likewise: a missing or numeric value must reach the literal fallback, not make the
  // processor discard the whole surface with its valid siblings.
  // A null or scalar element must reach the fallback too (paramList drops it), not discard the surface.
  // A params container that is not a list (an object, a scalar) falls to the literal fallback too.
  params: z
    .union([z.array(z.union([z.object({ name: z.unknown(), value: z.union([Text, z.unknown()]) }), z.null()]).catch(null)), z.unknown()])
    .optional(),
  url: Url.optional(),
};

export const Link = define(
  "Link",
  LINK_BIND,
  (p, _build, raw) => {
    const label = <InertText value={p.label} />;
    const hasUrl = literal(p.url) !== "";
    // A route counts as supplied when the message carried one, whatever it resolves to: a binding
    // that resolves to nothing, an empty string or an object is an unresolved route, not an absent one.
    const hasRoute = raw.route !== undefined || paramList(p.params).length > 0;
    // An internal route with its params is checked first, whether or not a url comes with it: a
    // route or param that is unknown, unused, repeated or unencodable leaves no link at all.
    const internal = hasRoute ? routeHref(p.route, paramList(p.params)) : null;
    if (hasRoute && internal === null) return plain(p);
    if (hasUrl) {
      // A url wins; the valid route and params it leaves unused are shown, not dropped.
      const href = safeHttpUrl(p.url);
      if (href === null) return plain(p);
      const anchor = (
        <a href={href} className="text-sky-700 underline" target="_blank" rel="noopener noreferrer">
          {label}
        </a>
      );
      return !hasRoute ? anchor : (
        <span>
          {anchor}
          <Shown value={p.route} />
          {paramTexts(p.params).map((q, i) => (
            <Shown key={i} value={q} />
          ))}
        </span>
      );
    }
    if (internal === null) return plain(p);
    return (
      <a href={internal} className="text-sky-700 underline">
        {label}
      </a>
    );
  },
  (p) => plain(p),
);

// ---- Table: rows from a data-model list, every cell a text node (or an in-console link) ----
const MAX_ROWS = 500;
type Col = { key: string; header: unknown; kind: string };
type Row = Record<string, unknown>;

const own = (row: Row, key: string): unknown => (Object.hasOwn(row, key) ? row[key] : undefined);
const scalar = (v: unknown) => (typeof v === "string" || typeof v === "number" || typeof v === "boolean" ? v : "");

// An age is a number of seconds (or an ISO time); anything else is shown as it came.
const seconds = (v: unknown, now: number = Date.now()): number | null => {
  const t = typeof v === "string" && /^\d{4}-\d\d-\d\d/.test(v) ? (now - Date.parse(v)) / 1000 : v;
  return typeof t === "number" && t >= 0 ? t : null;
};
const UNITS: [string, number][] = [["d", 86400], ["h", 3600], ["m", 60], ["s", 1]];
function ageText(v: unknown): string {
  const s = seconds(v);
  const u = UNITS.find(([, n]) => s! >= n) ?? UNITS[3];
  return s === null ? literal(v) : `${Math.floor(s / u[1])}${u[0]}`;
}
const num = (v: unknown, kind: string, now: number): number | null =>
  kind === "age" ? seconds(v, now) : typeof v === "number" || (typeof v === "string" && v.trim() !== "") ? (Number.isFinite(+v) ? +v : null) : null;

function compare(a: unknown, b: unknown, kind: string, now: number): number {
  const x = num(a, kind, now);
  const y = num(b, kind, now);
  // Counts and ages: numbers in numeric order, then everything else in text order (one total order).
  if (kind === "count" || kind === "age") {
    if (x !== null && y !== null) return x - y;
    if (x !== null) return -1;
    if (y !== null) return 1;
  }
  return literal(a).localeCompare(literal(b));
}

function TableView({ p }: { p: Resolved }) {
  const cols = (Array.isArray(p.columns) ? p.columns : []).filter(
    (c: unknown): c is Col => typeof c === "object" && c !== null && typeof (c as Col).key === "string",
  );
  // A column's identity for sorting: its key plus which same-keyed column it is, so reordering columns keeps the sort.
  // The kind is part of it: same-keyed columns of different kinds sort differently and must not trade places.
  const seen = new Map<string, number>();
  const ids = cols.map((c) => {
    const id = JSON.stringify([c.kind, c.key]);
    const n = seen.get(id) ?? 0;
    seen.set(id, n + 1);
    return `${n}:${id}`;
  });
  const rows: Row[] = useMemo(
    () => (Array.isArray(p.rows) ? p.rows : []).filter((r: unknown): r is Row => typeof r === "object" && r !== null && !Array.isArray(r)),
    [p.rows],
  );
  const [sort, setSort] = useState<{ col: string; dir: 1 | -1 } | null>(null);
  const [limit, setLimit] = useState(MAX_ROWS);
  const shown = useMemo(() => {
    const col = sort ? cols[ids.indexOf(sort.col)] : undefined;
    if (!sort || !col) return rows;
    const now = Date.now();
    return rows
      .map((r, i) => [r, i] as const)
      .sort(([a, i], [b, j]) => sort.dir * compare(own(a, col.key), own(b, col.key), col.kind, now) || i - j)
      .map(([r]) => r);
  }, [rows, sort, cols, ids]);
  const params = (Array.isArray(p.linkFields) ? p.linkFields : []).filter(
    (q: unknown): q is { name: string; field: string } =>
      typeof q === "object" && q !== null && typeof (q as { field?: unknown }).field === "string",
  );

  const cell = (c: Col, row: Row) => {
    const v = scalar(own(row, c.key));
    if (c.kind === "age") return <InertText value={ageText(v)} />;
    if (c.kind === "state") return <Badge variant="outline" className="border-slate-300 text-slate-700 dark:border-slate-500 dark:text-slate-200"><InertText value={v} /></Badge>;
    if (c.kind === "link" && typeof p.route === "string") {
      const href = routeHref(
        p.route,
        params.map((q) => ({ name: q.name, value: scalar(own(row, q.field)) })),
        true,
      );
      if (href !== null && literal(v) !== "")
        return (
          <a href={href} className="text-sky-700 underline dark:text-sky-300">
            <InertText value={v} />
          </a>
        );
    }
    return <InertText value={v} />;
  };

  return (
    <UiTable>
      <TableHeader>
        <TableRow>
          {cols.map((c, i) => (
            <TableHead key={i} aria-sort={sort?.col === ids[i] ? (sort.dir === 1 ? "ascending" : "descending") : undefined}>
              <button
                type="button"
                className="font-medium hover:underline text-slate-600 dark:text-slate-300"
                onClick={() => setSort((s) => (s?.col === ids[i] ? (s.dir === 1 ? { col: ids[i], dir: -1 } : null) : { col: ids[i], dir: 1 }))}
              >
                <InertText value={c.header} />
              </button>
            </TableHead>
          ))}
        </TableRow>
      </TableHeader>
      <TableBody>
        {shown.length === 0 ? (
          <TableRow>
            <TableCell colSpan={Math.max(cols.length, 1)} className="text-slate-500 dark:text-slate-400">
              {literal(p.empty) !== "" ? <InertText value={p.empty} /> : "no rows"}
            </TableCell>
          </TableRow>
        ) : (
          shown.slice(0, limit).map((row, i) => (
            <TableRow key={i}>
              {cols.map((c, j) => (
                <TableCell key={j}>{cell(c, row)}</TableCell>
              ))}
            </TableRow>
          ))
        )}
        {shown.length > limit && (
          <TableRow>
            <TableCell colSpan={Math.max(cols.length, 1)} className="text-slate-500 dark:text-slate-400">
              {`showing the first ${limit} of ${shown.length} rows; ${shown.length - limit} not shown `}
              <button type="button" className="text-sky-700 underline dark:text-sky-300" onClick={() => setLimit((n) => n + MAX_ROWS)}>
                show more rows
              </button>
            </TableCell>
          </TableRow>
        )}
      </TableBody>
    </UiTable>
  );
}

export const Table = define(
  "Table",
  {
    // Typed so the library resolves a data binding in them (an `unknown` is left as sent); a
    // malformed value falls to the empty table rather than discarding the surface.
    columns: z.array(z.object({ key: z.unknown(), header: Text.optional(), kind: z.unknown() }).catch({} as never)).catch([]),
    rows: z.union([z.array(z.unknown()), Text]).catch([]),
    empty: Text.optional(),
    route: z.string().optional(),
    linkFields: z.unknown().optional(),
  },
  (p) => <TableView p={p} />,
);

// "3d 4h", "5m 2s": whole seconds as a short age. Anything that is not a non-negative number shows nothing.
export function formatAge(v: unknown): string {
  const n = typeof v === "string" && v.trim() !== "" ? Number(v) : v;
  if (typeof n !== "number" || !Number.isFinite(n) || n < 0) return "";
  let s = Math.floor(n);
  const parts: string[] = [];
  for (const [unit, size] of [["d", 86400], ["h", 3600], ["m", 60], ["s", 1]] as const) {
    if (s >= size || (unit === "s" && parts.length === 0)) {
      parts.push(`${Math.floor(s / size)}${unit}`);
      s %= size;
    }
    if (parts.length === 2) break;
  }
  return parts.join(" ");
}

const ITEM_ID = /^[A-Za-z0-9._~-]+(\/[A-Za-z0-9._~-]+)*$/;
const records = (v: unknown): Resolved[] =>
  Array.isArray(v) ? v.filter((x): x is Resolved => typeof x === "object" && x !== null && !Array.isArray(x)) : [];
const strings = (v: unknown): string[] =>
  (Array.isArray(v) ? v : []).map(literal).filter((x) => x !== "");

function BoardCard({ item, href, other }: { item: Resolved; href: string | null; other: string }) {
  const kind = literal(item[other]);
  const owner = literal(item.owner);
  const age = formatAge(item.age_seconds);
  const reason = literal(item.reason);
  const blockers = strings(item.blocked_by);
  const body = (
    <Card className="flex flex-col gap-1 p-3">
      <span className="break-all text-xs text-slate-500">
        <InertText value={item.id} />
      </span>
      <span className="break-words text-sm font-medium">
        <InertText value={item.title} />
      </span>
      {kind !== "" ? (
        <span className="text-xs text-slate-500">
          <InertText value={kind} />
        </span>
      ) : null}
      {owner !== "" || age !== "" ? (
        <span className="text-xs text-slate-600">
          {owner !== "" ? <InertText value={owner} /> : null}
          {owner !== "" && age !== "" ? " · " : null}
          {age !== "" ? age : null}
        </span>
      ) : null}
      {reason !== "" ? (
        <span className="break-words text-xs text-amber-900">
          Reason: <InertText value={reason} />
        </span>
      ) : null}
      {blockers.length > 0 ? (
        <span className="break-words text-xs text-red-700">
          Blocked by:{" "}
          {blockers.map((b, i) => (
            <span key={i}>
              {i > 0 ? ", " : null}
              <InertText value={b} />
            </span>
          ))}
        </span>
      ) : null}
    </Card>
  );
  return href === null ? body : (
    <a href={href} className="block" draggable={false}>
      {body}
    </a>
  );
}

// What the library binds each literal item by: every string a Text, the rest left as sent. It never
// rejects (a null or a missing field is the schema's to judge, in isValidComponent): a bind that
// failed would make the processor discard the whole surface. An extra field is not bound: Surfaces
// drops it before the processor sees the message, and the binder strips any that reach it.
const BOUND_ITEM = z
  .object({
    id: Text.nullable().optional(),
    title: Text.nullable().optional(),
    owner: Text.nullable().optional(),
    state: Text.nullable().optional(),
    state_kind: Text.nullable().optional(),
    age_seconds: z.unknown(),
    reason: Text.nullable().optional(),
    blocked_by: z.union([z.array(Text), z.unknown()]).optional(),
  })
  .strip();

export const Board = define(
  "Board",
  {
    items: z.union([z.array(BOUND_ITEM), path]),
    group_by: z.string().optional(),
    columns: z.array(z.object({ value: Text, title: Text.optional() })).optional(),
    route: Text.optional(),
    id_param: z.string().optional(),
  },
  renderBoard,
  // A definition the schema rejects shows no board, except for an unknown literal route: the cards
  // are shown unlinked, with the route as inert text, as when a binding supplies that route.
  (p, build, raw) => {
    const { route, ...rest } = raw;
    if (route !== undefined && isValidComponent(rest)) return renderBoard(p, build, raw);
    return literal(p.route) !== "" ? (
      <p className="break-words text-xs text-slate-500">
        <InertText value={p.route} />
      </p>
    ) : null;
  },
);

function renderBoard(p: Resolved, _build: Rendering["buildChild"], raw: Resolved): ReactNode {
  const field = p.group_by === "state_kind" ? "state_kind" : "state";
  const items = records(p.items);
  const listed = records(p.columns).map((c) => ({ key: literal(c.value), title: literal(c.title) }));
  const columns = listed.map((c) => ({ ...c, items: [] as Resolved[] }));
  for (const item of items) {
    const key = literal(item[field]);
    let col = columns.find((c) => c.key === key);
    if (!col) {
      col = { key, title: "", items: [] };
      columns.push(col);
    }
    col.items.push(item);
  }
  // Defaults: the item route, and its one placeholder as the id param.
  // A route the message supplied that resolves to nothing is an unresolved route, not an absent one.
  const route = raw.route === undefined ? "/items/{id}" : literal(p.route);
  const holes = Array.from(route.matchAll(/\{([A-Za-z][A-Za-z0-9_]*)\}/g), (m) => m[1]);
  // A static route (no placeholder) has nothing to bind: its cards link to it as is, whatever id_param says.
  const idParam = holes.length === 0 ? undefined : typeof p.id_param === "string" ? p.id_param : holes.length === 1 ? holes[0] : undefined;
  // Model text becomes a URL only as plain segments joined by `/`; any other id leaves its card unlinked.
  // A route that cannot link (unknown, or lacking the id_param's placeholder) is shown as text.
  const unlinked = routeHref(route, idParam === undefined ? [] : [{ name: idParam, value: "x" }]) === null;
  const hrefOf = (item: Resolved): string | null =>
    unlinked
      ? null
      : idParam === undefined
        ? routeHref(route, [])
        : ITEM_ID.test(literal(item.id))
          ? routeHref(route, [{ name: idParam, value: literal(item.id) }], true)
          : null;
  const note = unlinked ? (
    <p className="break-words text-xs text-slate-500">
      Cards not linked: <InertText value={p.route} />
    </p>
  ) : null;
  if (columns.length === 0) return (
    <div className="flex flex-col gap-2">
      <p className="text-sm text-slate-500">No items</p>
      {note}
    </div>
  );
  return (
    <div className="flex flex-col gap-2">
    {note}
    <div className="flex flex-row items-start gap-3 overflow-x-auto">
      {columns.map((c, i) => (
        <section key={i} className="flex w-64 min-w-0 shrink-0 flex-col gap-2">
          <h4 className="flex items-center justify-between text-sm font-semibold">
            <span className="break-words">{c.title !== "" || c.key !== "" ? <InertText value={c.title !== "" ? c.title : c.key} /> : "(none)"}</span>
            <span className="text-xs font-normal text-slate-500">{c.items.length}</span>
          </h4>
          {c.items.map((item, j) => (
            <BoardCard key={j} item={item} href={hrefOf(item)} other={field === "state" ? "state_kind" : "state"} />
          ))}
        </section>
      ))}
    </div>
    </div>
  );
}
