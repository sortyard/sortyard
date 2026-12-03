// The only way a model-written string reaches the page (SY-DEC-023, CP-GENUI-EXPORT): a React text
// node. No markdown, no HTML, no escaping of our own; React inserts the characters as text.
// A Url value is a link only for http/https; anything else is shown as the same kind of text node.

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

export function UrlText({ value, children }: { value: unknown; children?: unknown }) {
  const href = safeHttpUrl(value);
  const shown = children === undefined ? literal(value) : literal(children);
  if (href === null) return <span>{shown}</span>;
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="text-sky-700 underline">
      {shown}
    </a>
  );
}

const ROUTE = /^\/[A-Za-z0-9._~\-/{}]*$/;
const PARAM = /^[A-Za-z0-9._~-]+$/;

/** An in-console href from a route template and params, or null when either holds anything but plain route characters. */
export function routeHref(template: unknown, params: { name: string; value: unknown }[]): string | null {
  const t = literal(template);
  if (!ROUTE.test(t) || t.includes("//") || t.split("/").some((seg) => seg === "." || seg === "..")) return null;
  const byName = new Map(params.map((p) => [p.name, literal(p.value)]));
  let ok = true;
  const path = t.replace(/\{([A-Za-z][A-Za-z0-9_]*)\}/g, (_m, name: string) => {
    const v = byName.get(name);
    if (v === undefined || !PARAM.test(v) || v === "." || v === "..") ok = false;
    return encodeURIComponent(v ?? "");
  });
  if (!ok || /[{}]/.test(path)) return null;
  return `#${path}`;
}
