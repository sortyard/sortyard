// The only way a model-written string reaches the page (SY-DEC-023, CP-GENUI-EXPORT): a React text
// node. No markdown, no HTML, no escaping of our own; React inserts the characters as text.
// A Url value is a link only for http/https; anything else is shown as the same kind of text node.
import { $defs } from "../../../spec/console-catalog.schema.json";

/** What a resolved Text/Url prop may be: anything but a string is shown as its plain form, or nothing. */
export function literal(value: unknown): string {
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return "";
}

export function InertText({ value }: { value: unknown }) {
  return <>{literal(value)}</>;
}

/** The URL itself when it is a plain http/https address, else null. */
export function safeHttpUrl(value: unknown): string | null {
  const s = literal(value);
  if (s === "" || s !== s.trim() || /[\u0000- \u007f-\u009f\\]/.test(s)) return null;
  let url: URL;
  try {
    url = new URL(s);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  // `https:` alone, or `http:foo`, parse in some engines; require the authority form.
  if (!/^https?:\/\/[^/?#]+/i.test(s) || url.hostname === "") return null;
  return url.href;
}

/** The routes Shell resolves today: the schema's list, the one source (SY-DEC-023). */
export const ROUTES: readonly string[] = $defs.Route.enum;

const PLACEHOLDER = /\{([A-Za-z][A-Za-z0-9_]*)\}/g;
const SEGMENT = /^[A-Za-z0-9._~-]+$/;

/**
 * An in-console href (`#/route`) from a route template and params, or null when it cannot be one:
 * a route Shell does not resolve, a param the template does not use or one it lacks, a repeated
 * param name, or a value that is not one plain segment or cannot be encoded. Never throws.
 */
export function routeHref(
  template: unknown,
  params: readonly { name: unknown; value: unknown }[],
  // An item id may hold `/`: encoded it is still one segment, and Shell reads the hash segment-wise.
  opts: { encodeAny?: boolean } = {},
): string | null {
  const t = literal(template);
  if (!ROUTES.includes(t)) return null;
  const used = new Set(Array.from(t.matchAll(PLACEHOLDER), (m) => m[1]));
  const byName = new Map<string, string>();
  for (const p of params) {
    if (typeof p?.name !== "string" || !used.has(p.name) || byName.has(p.name)) return null;
    // A value is a string as resolved: a bound number or boolean is not stringified into a link,
    // as a literal one is not (the schema types a param value Text).
    if (typeof p.value !== "string") return null;
    byName.set(p.name, p.value);
  }
  let path = t;
  for (const name of used) {
    const v = byName.get(name);
    if (v === undefined || v === "" || v === "." || v === "..") return null;
    if (!opts.encodeAny && !SEGMENT.test(v)) return null;
    try {
      path = path
        .split(`{${name}}`)
        .join(encodeURIComponent(v).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`));
    } catch {
      return null;
    }
  }
  return `#${path}`;
}
