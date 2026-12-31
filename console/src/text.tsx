// The only way a model-written string reaches the page (CP-GENUI-EXPORT): a React text
// node. No markdown, no HTML, no escaping of our own; React inserts the characters as text.
// A URL is a link only for http/https (safeHttpUrl).

/** Anything but a string is shown as its plain form, or nothing. */
function literal(value: unknown): string {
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
