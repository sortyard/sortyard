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
import { createContext, useContext, useMemo, useState, type ReactNode } from "react";
import { z } from "zod";
import { $defs } from "../../../spec/console-catalog.schema.json";
import { Badge } from "../components/ui/badge";
import { Card } from "../components/ui/card";
import { CodeBlock, CodeBlockContent } from "../components/ui/code-block";
import {
  Trace,
  TraceCollapsible,
  TraceCollapsibleTrigger,
  TraceDescription,
  TraceLine,
  TraceTitle,
} from "../components/ui/trace";
import { ChartBody } from "./chart";
import { Table as UiTable, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { InertText, isRowRoute, literal, ROUTES, routeHref, safeHttpUrl } from "./text";

// The schema's constraints, read from it (spec/console-catalog.schema.json is the one source);
// schema.test.ts runs a table of valid and invalid components through this and the schema.
const ID = new RegExp($defs.ComponentId.pattern, "u");
const PARAM_NAME = new RegExp($defs.Link.properties.params.items.properties.name.pattern);
export const TONES = $defs.Tone.enum;
const CHART_KINDS = $defs.Chart.properties.kind.enum;
const LEVELS = $defs.Heading.properties.level.enum;
const STATUSES: string[] = $defs.Timeline.properties.entries.items.properties.status.enum;
const FIELD_KINDS: string[] = $defs.Timeline.properties.row.properties.fields.items.properties.kind.enum;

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
    entered_at: Text.nullable().optional(),
    age_seconds: z.union([z.number().int().min(0), path]).nullable().optional(),
    reason: Text.nullable().optional(),
    blocked_by: z.union([z.array(Text), path]).nullable().optional(),
  })
  .passthrough();

// An entry's absent value may be omitted or null: either is 'not recorded', never a rejection.
const Absent = <T extends z.ZodTypeAny>(t: T) => t.nullable().optional();
const Entry = z
  .object({
    title: Text,
    status: z.enum(STATUSES as [string, ...string[]]),
    started_at: Absent(Text),
    ended_at: Absent(Text),
    fields: z.array(z.object({ label: Text, value: Absent(z.union([Text, Url])), url: Absent(Url) }).strict()).optional(),
    body: Absent(Text),
  })
  .strict();

/** The full validators: every constraint of the schema, on the raw component as sent. */
// Further items of a Board column: those of a value, of an owner, or of both.
const ALSO = z
  .object({ value: z.string().optional(), owner: z.string().optional() })
  .strict()
  .refine((a) => a.value !== undefined || a.owner !== undefined);

const VALID: Record<string, z.ZodTypeAny> = {
  Column: strict({ children: z.array(ChildId) }),
  Row: strict({ children: z.array(ChildId) }),
  Card: strict({ child: ChildId }),
  Heading: strict({ text: Text, level: z.number().refine((n) => LEVELS.includes(n)).optional() }),
  Text: strict({ text: Text }),
  Stat: strict({ label: Text, value: Text, delta: Text.optional() }),
  Badge: strict({ text: Text, tone: z.enum(TONES as [string, ...string[]]).optional() }),
  // Literal entries, or bound: rows from a data-model list and the row fields each entry reads
  // (the schema's if/then/else: entries alone, or rows and row together).
  Timeline: strict({
    entries: z.array(Entry).optional(),
    rows: path.optional(),
    row: z
      .object({
        title: KEY,
        started_at: KEY,
        ended_at: KEY,
        fields: z.array(z.object({ label: z.string(), key: KEY, kind: z.enum(FIELD_KINDS as [string, ...string[]]).optional() }).strict()).optional(),
      })
      .strict()
      .optional(),
    repository: Text.optional(),
    empty: Text.optional(),
  }).refine((t: Record<string, unknown>) => (t.entries !== undefined ? t.rows === undefined && t.row === undefined : t.rows !== undefined && t.row !== undefined)),
  Chart: strict({
    kind: z.enum(CHART_KINDS as [string, ...string[]]),
    data: path,
    x: KEY,
    y: KEY,
    label: Text.optional(),
    xLabel: Text.optional(),
  }),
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
    more: z.array(path).optional(),
    group_by: z.enum(["state", "state_kind"]),
    columns: z
      .array(z.object({ value: Text, title: Text.optional(), also: z.array(ALSO).optional() }).strict())
      .optional(),
    empty: Text.optional(),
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
      // A component bound to a failed binding shows that binding's error in its place.
      return <Guarded raw={raw}>{rawOk ? render(declared, buildChild, raw) : invalid(declared, buildChild, raw)}</Guarded>;
    }) as never,
  );
  return { ...impl, tagName: `sortyard-console-${name.toLowerCase()}`, element: class extends PlainHost {} };
}

/**
 * The data-model paths whose binding failed, each with the error to show (the view runtime's
 * failed reads). A component bound to one of them renders that error where its data would be.
 */
export interface FailedBinding {
  path: string;
  error: ReactNode;
  /** Paths below this one that another binding answered: data read there is not this failure's. */
  answeredBelow?: readonly string[];
}
export const FailedBindings = createContext<readonly FailedBinding[]>([]);

/** Every absolute data-model path a component's raw props bind to (`{"@path": "/..."}`), at any depth. */
export function boundPaths(v: unknown, out = new Set<string>()): Set<string> {
  if (Array.isArray(v)) v.forEach((x) => boundPaths(x, out));
  else if (typeof v === "object" && v !== null)
    for (const [k, x] of Object.entries(v)) {
      if (k === "@path" && typeof x === "string") out.add(x);
      else boundPaths(x, out);
    }
  return out;
}
/** Whether two data-model paths overlap: one is the other or lies below it. */
export const overlaps = (a: string, b: string) => a === b || a.startsWith(b + "/") || b.startsWith(a + "/");
/**
 * Whether a failed binding takes away the data at path `p`: the paths overlap and `p` does not lie
 * at or below a deeper binding that was answered (its data was fetched despite the outer failure).
 */
export const failedAt = (f: FailedBinding, p: string) =>
  overlaps(p, f.path) && !(f.answeredBelow ?? []).some((a) => p === a || p.startsWith(a + "/"));

function Guarded({ raw, children }: { raw: Resolved; children: ReactNode }) {
  const failed = useContext(FailedBindings);
  if (!failed.length) return children;
  const paths = [...boundPaths(raw)].filter((p) => p.startsWith("/"));
  const hit = failed.filter((f) => paths.some((p) => failedAt(f, p)));
  if (!hit.length) return children;
  // The errors stand where the failed data would be; a component that also binds data a binding
  // answered still shows that data (a Stat keeps its label when only its value failed).
  const intact = paths.some((p) => !failed.some((f) => failedAt(f, p)));
  return (
    <>
      {hit.map((f) => f.error)}
      {intact ? children : null}
    </>
  );
}

/** A view's binding, and whether its whole answer is in the data model. */
export interface BindingState {
  path: string;
  answered: boolean;
}
export const BindingStates = createContext<readonly BindingState[]>([]);

/**
 * What a list component shows when it has no rows: `children` (its empty text) only when the list
 * bound at `of` is known to be empty. Before its binding's answer it is Loading; when the binding
 * failed nothing is said here, as its error already stands above (Guarded). `of` may be several
 * lists (a Board's): Loading while any of them is unanswered, empty only when all are known to be.
 */
function NoRows({ of, children }: { of: unknown; children: ReactNode }) {
  const states = useContext(BindingStates);
  const failed = useContext(FailedBindings);
  const paths = (Array.isArray(of) ? of : [of]).map((o) => asObject(o)["@path"]).filter((p): p is string => typeof p === "string");
  const read = paths.filter((p) => !failed.some((f) => failedAt(f, p)));
  const loading = read.some((p) => {
    // The deepest binding at or above the list writes it; with none, those below it do.
    const above = states.filter((b) => p === b.path || p.startsWith(b.path + "/")).sort((a, b) => b.path.length - a.path.length);
    const writers = above.length ? above.slice(0, 1) : states.filter((b) => overlaps(p, b.path));
    return writers.some((b) => !b.answered);
  });
  if (loading) return <span role="status">Loading…</span>;
  return read.length < paths.length ? null : children;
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
  <p className="whitespace-pre-wrap break-words text-sm text-slate-700 dark:text-slate-200">
    <InertText value={p.text} />
  </p>
));

// A value bound to a list of scalars (an item's blocked_by) is shown joined by ", ", "none" when empty.
export const Stat = define("Stat", { label: Text, value: z.union([Text, z.array(z.unknown())]), delta: Text.optional() }, (p) => (
  <div className="flex flex-col gap-0.5">
    <span className="text-xs text-slate-500 dark:text-slate-400">
      <InertText value={p.label} />
    </span>
    <span className="break-words text-2xl font-semibold">
      <InertText value={Array.isArray(p.value) ? listText(p.value) || "none" : p.value} />
    </span>
    {literal(p.delta) !== "" ? (
      <span className="break-words text-xs text-slate-600 dark:text-slate-300">
        <InertText value={p.delta} />
      </span>
    ) : null}
  </div>
));

const TONE_VARIANT = { neutral: "default", info: "outline", success: "default", warning: "default", danger: "destructive" } as const;
const TONE_CLASS: Record<string, string> = {
  neutral: "",
  info: "border-sky-200 bg-sky-50 text-sky-800 dark:border-sky-800 dark:bg-sky-950 dark:text-sky-200",
  success: "border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-800 dark:bg-emerald-950 dark:text-emerald-200",
  warning: "border-amber-200 bg-amber-50 text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200",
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

// --- Timeline: a task's chain on one timeline (DESIGN §6.0). ---

const STATUS_TONE: Record<string, { label: string; variant: "default" | "outline" | "destructive"; cls: string }> = {
  running: { label: "running", variant: "outline", cls: "border-sky-200 bg-sky-50 text-sky-800 dark:border-sky-800 dark:bg-sky-950 dark:text-sky-200" },
  done: { label: "done", variant: "default", cls: "border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-800 dark:bg-emerald-950 dark:text-emerald-200" },
  error: { label: "error", variant: "destructive", cls: "" },
  pending: { label: "pending", variant: "default", cls: "" },
  absent: { label: "not recorded", variant: "outline", cls: "text-slate-500 dark:text-slate-400" },
};

const NOT_RECORDED = <span className="italic text-slate-500 dark:text-slate-400">not recorded</span>;

const asObject = (v: unknown): Resolved => (typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Resolved) : {});

// "1m 05s" from two timestamps, or null when either is absent or not a time.
function duration(start: unknown, end: unknown): string | null {
  const a = Date.parse(literal(start));
  const b = Date.parse(literal(end));
  if (Number.isNaN(a) || Number.isNaN(b) || b < a) return null;
  const s = Math.round((b - a) / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m ${String(s % 60).padStart(2, "0")}s` : `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}

// A body is plain text; JSON detail (an object or array) is re-indented from the text as recorded, so
// no number or string is read into a JavaScript value and changed (9007199254740993 stays), anything
// else is shown as sent. It is re-indented only once its line is expanded: a collapsed line holds the
// text as recorded and does no formatting work.
const MAX_INDENT = 16;
const JSON_TOKEN = /"(?:[^"\\]|\\.)*"|[^\s{}[\]:,"]+/y;
function bodyText(v: unknown): string {
  const s = literal(v);
  if (!/^\s*[[{]/.test(s)) return s;
  try {
    if (typeof JSON.parse(s) !== "object") return s;
  } catch {
    return s;
  }
  // Indentation stops growing past MAX_INDENT levels, so deep nesting costs linear, not quadratic, text.
  let out = "";
  let depth = 0;
  const nl = () => `\n${"  ".repeat(Math.min(depth, MAX_INDENT))}`;
  for (let i = 0; i < s.length; ) {
    const c = s[i];
    if (/\s/.test(c)) {
      i++;
    } else if (c === "{" || c === "[") {
      const close = c === "{" ? "}" : "]";
      let j = i + 1;
      while (j < s.length && /\s/.test(s[j])) j++;
      if (s[j] === close) {
        out += c + close;
        i = j + 1;
      } else {
        depth++;
        out += c + nl();
        i++;
      }
    } else if (c === "}" || c === "]") {
      depth--;
      out += nl() + c;
      i++;
    } else if (c === ",") {
      out += "," + nl();
      i++;
    } else if (c === ":") {
      out += ": ";
      i++;
    } else {
      JSON_TOKEN.lastIndex = i;
      const m = JSON_TOKEN.exec(s);
      if (!m) return s;
      out += m[0];
      i += m[0].length;
    }
  }
  return out;
}

function TimelineField({ field }: { field: Resolved }) {
  // `value` is Text or Url: an http/https address is the Url form and links; anything else is Text,
  // inert. `url` is a Url and is shown in place of the value when recorded. Either way the shown
  // string is a text node, and a link's href is only ever an http/https URL (safeHttpUrl).
  // A bound pull_request field carries its own link text (`text`, "#12") beside the address it made.
  const isUrl = literal(field.url) !== "";
  const shown = isUrl ? field.url : field.value;
  const href = safeHttpUrl(shown);
  const label = isUrl && literal(field.text) !== "" ? field.text : shown;
  let value: ReactNode;
  if (literal(shown) === "") value = NOT_RECORDED;
  else if (href !== null) {
    value = (
      <a href={href} className="text-sky-700 underline dark:text-sky-300" target="_blank" rel="noopener noreferrer">
        <InertText value={label} />
      </a>
    );
  } else value = <InertText value={shown} />;
  return (
    <div className="flex min-w-0 gap-2 text-xs">
      <dt className="min-w-0 max-w-[40%] shrink-0 text-slate-500 [overflow-wrap:anywhere] dark:text-slate-400">
        <InertText value={field.label} />
      </dt>
      <dd className="min-w-0 [overflow-wrap:anywhere]">{value}</dd>
    </div>
  );
}

function TimelineEntry({ entry }: { entry: Resolved }) {
  const [expanded, setExpanded] = useState(false);
  const status = STATUS_TONE[STATUSES.includes(entry.status) ? entry.status : "absent"];
  const started = literal(entry.started_at) !== "";
  const ended = literal(entry.ended_at) !== "";
  const took = duration(entry.started_at, entry.ended_at);
  const fields = (Array.isArray(entry.fields) ? entry.fields : []).map(asObject);
  const hasBody = literal(entry.body) !== "";
  const formatted = useMemo(() => (expanded ? bodyText(entry.body) : ""), [expanded, entry.body]);
  const line = (
    <TraceLine status={entry.status === "running" || entry.status === "error" || entry.status === "pending" ? entry.status : undefined}>
      <Badge variant={status.variant} className={status.cls}>
        {status.label}
      </Badge>
      <TraceTitle className="font-semibold text-slate-900 dark:text-slate-100">
        {/* A bound row that does not hold its title field gives a null title: not recorded. */}
        {entry.title === null || entry.title === undefined ? NOT_RECORDED : <InertText value={entry.title} />}
      </TraceTitle>
      {took !== null ? <TraceDescription className="text-slate-600 dark:text-slate-300">{took}</TraceDescription> : null}
    </TraceLine>
  );
  // Times and fields are always visible; only the body is behind the expansion.
  const meta = (
    <div className="ml-1 flex flex-col gap-1 border-l border-slate-200 py-1 pl-4 dark:border-slate-700">
      <div className="flex flex-wrap gap-x-4 text-xs text-slate-600 dark:text-slate-300">
        <span>started: {started ? <InertText value={entry.started_at} /> : NOT_RECORDED}</span>
        <span>ended: {ended ? <InertText value={entry.ended_at} /> : NOT_RECORDED}</span>
      </div>
      {fields.length > 0 ? (
        <dl className="flex flex-col gap-1">
          {fields.map((f, i) => (
            <TimelineField key={i} field={f} />
          ))}
        </dl>
      ) : null}
      {hasBody ? null : <span className="text-xs">body: {NOT_RECORDED}</span>}
    </div>
  );
  if (!hasBody) {
    return (
      <div>
        {line}
        {meta}
      </div>
    );
  }
  return (
    <TraceCollapsible open={expanded} onOpenChange={setExpanded}>
      <TraceCollapsibleTrigger>{line}</TraceCollapsibleTrigger>
      {meta}
      {/* The body stays in the DOM, hidden until expanded (a plain element: the library's content
          part would unmount it and give it a generated id, which differs from render to render). */}
      <div data-slot="trace-collapsible-content" data-state={expanded ? "open" : "closed"} hidden={!expanded} className="mt-2 mb-1 ml-1 min-w-0">
        <CodeBlock size="sm">
          <CodeBlockContent wrap>
            <InertText value={expanded ? formatted : entry.body} />
          </CodeBlockContent>
        </CodeBlock>
      </div>
    </TraceCollapsible>
  );
}

// Text typed here so the library resolves a data-model path inside a nested entry; `.catch` keeps
// a malformed entry from making the processor discard the whole surface.
const ENTRY_BIND = z.object({
  title: Text.optional(),
  status: z.unknown(),
  started_at: Absent(Text),
  ended_at: Absent(Text),
  fields: z.array(z.object({ label: Text.optional(), value: Absent(z.union([Text, Url])), url: Absent(Url) }).passthrough()).optional(),
  body: Absent(Text),
});

// A bound Timeline's entry from one row: each named row field read as Table reads a column's key
// (a "/" key the row does not hold is a nested field); a field the row does not hold, or holds as
// anything but a scalar, is absent ('not recorded'). Done when the end is recorded, else running.
function rowEntry(row: Row, names: Resolved, repository: unknown): Resolved {
  const read = (key: unknown): string | null => {
    const v = typeof key === "string" ? literal(scalar(own(row, key))) : "";
    return v === "" ? null : v;
  };
  // A field's value by its kind: a list of scalars joined ('none' when empty, 'not recorded' when
  // the row holds no list), or a pull request number with the address of that pull request.
  const value = (f: Resolved): Resolved => {
    if (f.kind === "list") {
      const v = typeof f.key === "string" ? own(row, f.key) : undefined;
      return { label: f.label, value: Array.isArray(v) ? listText(v) || "none" : null };
    }
    const v = read(f.key);
    if (f.kind !== "pull_request" || v === null) return { label: f.label, value: v };
    const repo = literal(repository);
    const linked = /^[1-9][0-9]*$/.test(v) && /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo);
    return { label: f.label, value: `#${v}`, url: linked ? `https://github.com/${repo}/pull/${v}` : null, text: `#${v}` };
  };
  const ended = read(names.ended_at);
  return {
    title: read(names.title),
    status: ended === null ? "running" : "done",
    started_at: read(names.started_at),
    ended_at: ended,
    fields: (Array.isArray(names.fields) ? names.fields : []).map(asObject).map(value),
  };
}

export const Timeline = define(
  "Timeline",
  // Entries are checked against the schema in isValidComponent; binding never rejects.
  {
    entries: z.array(ENTRY_BIND.catch({} as never)).catch([]).optional(),
    rows: z.union([z.array(z.unknown()), Text]).catch([]).optional(),
    // The row field names, read as sent (the schema checks them in isValidComponent).
    row: z.unknown().optional(),
    repository: Text.optional(),
    empty: Text.optional(),
  },
  (p, _build, raw) => {
    // A component that names its row fields is bound: one entry per row of `rows`, in row order.
    const bound = typeof p.row === "object" && p.row !== null && !Array.isArray(p.row);
    const entries = bound
      ? (Array.isArray(p.rows) ? p.rows : [])
          .filter((r: unknown): r is Row => typeof r === "object" && r !== null && !Array.isArray(r))
          .map((r: Row) => rowEntry(r, p.row as Resolved, p.repository))
      : Array.isArray(p.entries)
        ? p.entries.map(asObject)
        : [];
    // The repository the pull request fields link into is named, as text, above the entries.
    const repository =
      literal(p.repository) !== "" ? (
        <p className="text-xs text-slate-600 dark:text-slate-300">
          Repository: <InertText value={p.repository} />
        </p>
      ) : null;
    if (entries.length === 0)
      return (
        <>
          {repository}
          <p className="text-sm text-slate-500 dark:text-slate-400">
            <NoRows of={raw.rows}>{literal(p.empty) !== "" ? <InertText value={p.empty} /> : "No entries"}</NoRows>
          </p>
        </>
      );
    return (
      <>
        {repository}
        <Trace>
          {entries.map((e, i) => (
            <TimelineEntry key={i} entry={e} />
          ))}
        </Trace>
      </>
    );
  },
);

export const Chart = define(
  "Chart",
  { kind: z.string(), data: z.union([z.array(z.unknown()), path]), x: z.string(), y: z.string(), label: Text.optional(), xLabel: Text.optional() },
  (p, _build, raw) => <ChartBody {...p} empty={<NoRows of={raw.data}>No data</NoRows>} />,
);

// ---- Table: rows from a data-model list, every cell a text node (or an in-console link) ----
const MAX_ROWS = 500;
type Col = { key: string; header: unknown; kind: string };
type Row = Record<string, unknown>;

const ownField = (row: unknown, key: string): unknown =>
  typeof row === "object" && row !== null && !Array.isArray(row) && Object.hasOwn(row, key) ? (row as Row)[key] : undefined;
// A row field by its key; a key the row does not hold that has "/" in it names a nested field
// ("counts/queue": the row's counts object's queue), each step an own field of an object.
const own = (row: Row, key: string): unknown =>
  Object.hasOwn(row, key) || !key.includes("/") ? ownField(row, key) : key.split("/").reduce<unknown>((v, k) => ownField(v, k), row);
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

// A list cell: a list's text values joined by commas (anything else in it is left out); a value
// that is not a list is shown as it came.
const listText = (v: unknown): string => (Array.isArray(v) ? v.map(literal).filter((t) => t !== "").join(", ") : literal(v));

function compare(a: unknown, b: unknown, kind: string, now: number): number {
  if (kind === "list") return listText(a).localeCompare(listText(b));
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

function TableView({ p, rowsFrom }: { p: Resolved; rowsFrom: unknown }) {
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
    if (c.kind === "list") return <InertText value={listText(own(row, c.key))} />;
    const v = scalar(own(row, c.key));
    if (c.kind === "age") return <InertText value={ageText(v)} />;
    if (c.kind === "state") return <Badge variant="outline" className="border-slate-300 text-slate-700 dark:border-slate-600 dark:text-slate-200"><InertText value={v} /></Badge>;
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
              <NoRows of={rowsFrom}>{literal(p.empty) !== "" ? <InertText value={p.empty} /> : "no rows"}</NoRows>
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
  (p, _build, raw) => <TableView p={p} rowsFrom={raw.rows} />,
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
  // Without its age, the time since it entered its state (none before it, whatever this clock says);
  // an `entered_at` that is no time is shown as it came.
  const since = Date.parse(literal(item.entered_at));
  const age = item.age_seconds != null ? formatAge(item.age_seconds) : Number.isNaN(since) ? literal(item.entered_at) : formatAge(Math.max(0, (Date.now() - since) / 1000));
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
        <span className="break-words text-xs text-amber-900 dark:text-amber-200">
          Reason: <InertText value={reason} />
        </span>
      ) : null}
      {blockers.length > 0 ? (
        <span className="break-words text-xs text-red-700 dark:text-red-300">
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
    entered_at: Text.nullable().optional(),
    age_seconds: z.unknown(),
    reason: Text.nullable().optional(),
    blocked_by: z.union([z.array(Text), z.unknown()]).optional(),
  })
  .strip();

export const Board = define(
  "Board",
  {
    items: z.union([z.array(BOUND_ITEM), path]),
    more: z.array(Text).optional(),
    group_by: z.string().optional(),
    columns: z.array(z.object({ value: Text, title: Text.optional(), also: z.unknown() })).optional(),
    empty: Text.optional(),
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

// The items of several lists, each once: one that moved between two reads is in both, and is shown
// where it was entered last.
function merged(lists: Resolved[][]): Resolved[] {
  const at = (i: Resolved) => Date.parse(literal(i.entered_at)) || 0;
  const byId = new Map<string, Resolved>();
  for (const item of lists.flat()) {
    const id = literal(item.id);
    const had = byId.get(id);
    if (!had || at(item) > at(had)) byId.set(id, item);
  }
  return [...byId.values()];
}

function renderBoard(p: Resolved, _build: Rendering["buildChild"], raw: Resolved): ReactNode {
  const field = p.group_by === "state_kind" ? "state_kind" : "state";
  const more: unknown[] = Array.isArray(raw.more) ? raw.more : [];
  const items = more.length ? merged([p.items, ...(Array.isArray(p.more) ? p.more : [])].map(records)) : records(p.items);
  const sources = [raw.items, ...more];
  const listed = records(p.columns).map((c) => ({ key: literal(c.value), title: literal(c.title), also: records(c.also) }));
  const columns = listed.map((c) => ({ ...c, items: [] as Resolved[] }));
  for (const item of items) {
    const key = literal(item[field]);
    let col =
      columns.find((c) => c.also.some((a) => (a.value === undefined || a.value === key) && (a.owner === undefined || a.owner === literal(item.owner)))) ??
      columns.find((c) => c.key === key);
    if (!col) {
      col = { key, title: "", also: [], items: [] };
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
  const empty = literal(p.empty);
  if (columns.length === 0 || (items.length === 0 && empty !== "")) return (
    <div className="flex flex-col gap-2">
      <p className="text-sm text-slate-500"><NoRows of={sources}>{empty !== "" ? <InertText value={empty} /> : "No items"}</NoRows></p>
      {note}
    </div>
  );
  const board = (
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
  );
  return (
    <div className="flex flex-col gap-2">
      {note}
      {/* Listed columns that all count 0 say there is nothing, as an empty text does. */}
      {items.length === 0 ? <NoRows of={sources}>{board}</NoRows> : board}
      {/* While one of several lists is still being read, the cards shown are not all of them. */}
      {items.length > 0 && more.length > 0 ? <NoRows of={sources}>{null}</NoRows> : null}
    </div>
  );
}
