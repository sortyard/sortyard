// The console's address as it stands, before any screen is named from it (routes.ts).

/**
 * The bind-link page (src/sortyard/notify/dispatcher.py redemption_link):
 * `<console>/workspaces/<workspace>/notify/links#<notification id>`. The id is a secret carried in
 * the fragment, so this path is reserved before any routing: its fragment is never a console route,
 * so it never becomes an item id or any API request target.
 */
const BIND_LINK = /\/workspaces\/[^/]+\/notify\/links\/?$/;
export const isBindLink = (loc: { pathname: string } = window.location): boolean => BIND_LINK.test(loc.pathname);

/**
 * The console path after /console/, as segments: the pathname's, else the hash's (`#/board`).
 * A bind link's fragment is never read (isBindLink): its segments are its pathname's alone.
 */
export function consoleSegments(loc: { pathname: string; hash: string } = window.location): string[] | null {
  const path = loc.pathname.replace(/^\/console\/?/, "");
  const raw = isBindLink(loc) ? path : loc.hash.replace(/^#\/*/, "") || path;
  try {
    return raw.split("/").filter((s, i, a) => s !== "" || i < a.length - 1).map(decodeURIComponent);
  } catch {
    return null;
  }
}
