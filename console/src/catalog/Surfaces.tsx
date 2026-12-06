// Renders A2UI messages against Sortyard's own catalog only (SY-DEC-023). Nothing is checked here
// on the wire shape: the catalog is enforced where each component renders (components.tsx), so
// every message shape the MessageProcessor accepts is held to the same rules.
import { A2uiSurface } from "@a2ui/react";
import { MessageProcessor } from "@a2ui/web_core";
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { $defs } from "../../../spec/console-catalog.schema.json";
import { ENDED_KEY, FailedBindings, type FailedBinding } from "./components";
import { catalog } from "./registry";

// The processor walks every property of every component for function calls and reserved keys and
// rejects the whole message set on an unknown one; the catalog has no functions, so such a key
// inside a Link's params would discard the surface and its valid siblings. Link renders a malformed
// params as literal text, so inside a Link's params every reserved ("@"-prefixed) key other than an
// entry value that is exactly a data binding is renamed, which makes it an ordinary malformed entry
// for Link to fall back on, and anything nested deeper than the limit is cut to null. Link
// components are found only in the message's component lists: the data model (`value`,
// `dataModel`) is data, not components, and is passed on untouched.
// A Board item's fields beyond the ones a card reads are dropped here, before the processor walks
// them: they are not read, and a reserved key inside one would discard the surface and its siblings.
const BOARD_ITEM_KEYS = new Set(Object.keys($defs.BoardItem.properties));
// A literal ended_blockers map is keyed by item ids, and an id such as `constructor` or `toString`
// would be renamed below like any risky key, losing the blocker it names: each key of such a map is
// passed on prefixed with ENDED_KEY ("=", which no risky key starts with), and components.tsx strips
// it again. The result is still a map the catalog accepts, so the check made where the Board renders
// (isValidComponent) judges it as the saved view's own check did. A binding is passed on as sent.
// Any other value (an older saved Board's, such as [] or a map holding a non-Text value) is accepted
// and not read, so it is dropped: passed on, a binding-shaped entry inside it would make the Board read that path, and a failed read
// would replace its cards with an error.
const DROP = Symbol("drop");
const endedBlockers = (v: unknown): unknown => {
  if (typeof v !== "object" || v === null || Array.isArray(v)) return DROP;
  if (Object.hasOwn(v, "@path")) return v;
  // A map is the catalog's only when every value is Text (a string or a binding); a map holding any
  // other value (`{"sy-x": [{"@path": "/gone"}]}`) is an older saved Board's, accepted and not read.
  if (!Object.values(v).every((x) => typeof x === "string" || isBinding(x))) return DROP;
  return Object.fromEntries(Object.entries(v).map(([k, x]) => [ENDED_KEY + k, x]));
};
const boardItem = (e: unknown) =>
  typeof e !== "object" || e === null || Array.isArray(e)
    ? e
    : Object.fromEntries(
        Object.entries(e)
          .filter(([k]) => BOARD_ITEM_KEYS.has(k))
          .map(([k, x]) => (k === "ended_blockers" ? [k, endedBlockers(x)] : [k, x]))
          .filter(([, x]) => x !== DROP),
      );
const DEPTH = 64;
const DATA_KEYS = new Set(["value", "dataModel"]);
// Keys the processor would coerce or call (valueOf, toString, ...) are renamed with the reserved ones.
const risky = (k: string) => k.startsWith("@") || k in Object.prototype;
const rename = (k: string) => (k.startsWith("@") ? `x-${k.slice(1)}` : `x-${k}`);
const own = (o: object, k: string, v: unknown) =>
  Object.defineProperty(o, k, { value: v, enumerable: true, writable: true, configurable: true });
// Renamed keys never overwrite a value the model supplied under the target name.
const fresh = (o: object, k: string) => {
  let n = k;
  while (Object.prototype.hasOwnProperty.call(o, n)) n = `x-${n}`;
  return n;
};
function defang(v: unknown, depth: number, inComponent = false): unknown {
  // No depth limit here: the processor accepts nested batches of any depth, so a Link in one must be
  // found too (a stack overflow on absurd nesting is caught in process() like any malformed set).
  if (typeof v !== "object" || v === null) return v;
  if (Array.isArray(v)) return v.map((x) => defang(x, depth + 1, inComponent));
  const o = v as Record<string, unknown>;
  // Any object with an id is a component, whether or not an update to an existing one repeats its
  // `component`, so its params are held to the Link rule.
  const isLink = typeof o.id === "string";
  const out: Record<string, unknown> = {};
  // A binding the data model refuses (it throws resolving it) is replaced by an empty string.
  if (Object.keys(o).length === 1 && typeof o["@path"] === "string" && !allowed(o["@path"])) return "";
  // Everything inside a component is component props (a Timeline field's `value` is a Text prop, not
  // a data-model payload), so only a message-level `value`/`dataModel` is passed on untouched.
  const within = inComponent || isLink;
  if (within && isBinding(o)) return o;
  for (const [k, x] of Object.entries(o)) {
    if (isLink && k === "params") own(out, k, params(x));
    else if (isLink && k === "items" && (o.component === "Board" || o.component === undefined) && Array.isArray(x)) own(out, k, defang(x.map(boardItem), depth + 1, true));
    // Inside a component's props only a data binding may use a reserved key; any other reserved key
    // would make the processor discard the whole surface, so it is renamed and the prop is simply
    // malformed. The component's own keys are left as sent: `@catalogId` routes it to a catalog, and
    // a component asking for an unregistered catalog must still be rejected, not rendered by ours.
    else own(out, inComponent && risky(k) ? fresh(out, rename(k)) : k, DATA_KEYS.has(k) && !within ? x : defang(x, depth + 1, within));
  }
  return out;
}
// The data model refuses these path segments by throwing while the surface is set up.
const FORBIDDEN = new Set(["__proto__", "constructor", "prototype"]);
const allowed = (path: string) =>
  !path.split("/").some((seg) => FORBIDDEN.has(seg.replace(/~([01])/g, (_, g) => (g === "1" ? "/" : "~"))));
const isBinding = (v: unknown) => {
  if (typeof v !== "object" || v === null || Array.isArray(v) || Object.keys(v).length !== 1) return false;
  const path = (v as Record<string, unknown>)["@path"];
  return typeof path === "string" && allowed(path);
};
function params(v: unknown): unknown {
  if (!Array.isArray(v)) return neutralize(v, 0);
  return v.map((e) => {
    if (typeof e !== "object" || e === null || Array.isArray(e)) return neutralize(e, 0);
    const out: Record<string, unknown> = {};
    for (const [k, x] of Object.entries(e)) own(out, fresh(out, k !== "name" && k !== "value" ? rename(k) : k), k === "value" && isBinding(x) ? x : neutralize(x, 0));
    return out;
  });
}
function neutralize(v: unknown, depth: number): unknown {
  if (typeof v !== "object" || v === null) return v;
  if (depth >= DEPTH) return null;
  if (Array.isArray(v)) return v.map((x) => neutralize(x, depth + 1));
  const out: Record<string, unknown> = {};
  for (const [k, x] of Object.entries(v)) own(out, fresh(out, risky(k) ? rename(k) : k), neutralize(x, depth + 1));
  return out;
}

function process(messages: unknown[]): MessageProcessor<never> | null {
  try {
    const p = new MessageProcessor([catalog] as never);
    p.processMessages(defang(messages, 0) as never);
    return p as never;
  } catch {
    // A malformed message set shows nothing rather than a half-built surface.
    return null;
  }
}

/**
 * `messages` build the surfaces; `updates` (updateDataModel messages, the view runtime's binding
 * answers) are applied to that same processor as they change, so the surfaces keep their state.
 */
export function Surfaces({
  messages,
  updates,
  notices,
  failed = NO_FAILURES,
}: {
  messages: unknown[];
  updates?: unknown[];
  /** Shown inside a surface, above its components, by surface id (a failed binding no component binds). */
  notices?: Record<string, ReactNode>;
  /** Failed bindings: each component bound to one shows its error in place of its data. */
  failed?: readonly FailedBinding[];
}) {
  const processor = useMemo(() => process(messages), [messages]);
  const [surfaces, setSurfaces] = useState(() => [...(processor?.model.surfacesMap.values() ?? [])]);
  useEffect(() => {
    if (!processor) return setSurfaces([]);
    const sync = () => setSurfaces([...processor.model.surfacesMap.values()]);
    sync();
    const a = processor.onSurfaceCreated(sync);
    const b = processor.onSurfaceDeleted(sync);
    return () => {
      a.unsubscribe();
      b.unsubscribe();
    };
  }, [processor]);
  useEffect(() => {
    if (!processor || !updates?.length) return;
    for (const u of updates) {
      try {
        processor.processMessages(defang([u], 0) as never);
      } catch {
        // One update the processor refuses leaves the surface and the other updates as they are.
      }
    }
  }, [processor, updates]);
  return (
    <FailedBindings.Provider value={failed}>
    <div className="flex flex-col gap-4">
      {surfaces.map((s) => (
        <div key={s.id} data-surface={s.id} className="flex flex-col gap-2">
          {notices && Object.hasOwn(notices, s.id) ? notices[s.id] : null}
          <A2uiSurface surface={s as never} />
        </div>
      ))}
    </div>
    </FailedBindings.Provider>
  );
}
const NO_FAILURES: readonly FailedBinding[] = [];
