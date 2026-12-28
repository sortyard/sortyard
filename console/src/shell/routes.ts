// The console's addresses: what each names, and the paths the frame writes.
import { SETTINGS_PAGES, type SettingsPageId } from "../settings/pages";
import { consoleSegments, isBindLink } from "../views/runtime";
import { NAV_ITEMS } from "./nav-items";

// The frame's fixed screens: those a link may name, and the two only the frame opens.
export type ScreenId = "overview" | "inbox" | "views" | "settings";
export const SCREEN_LABELS: Record<ScreenId, string> = {
  overview: NAV_ITEMS[0].label,
  inbox: "Inbox",
  views: "Classic views",
  settings: NAV_ITEMS[1].label,
};
export const screenPath = (id: ScreenId, page?: SettingsPageId): string =>
  id === "overview" ? "/console/" : `/console/${id}${page ? `/${page}` : ""}`;

// An internal Link renders as `#/<route>` (text.tsx routeHref). `#/items/<id>` (the schema's
// `/items/{id}`, what a Board card links to) is the item destination.
const ITEM_ROUTE = "items";
// `notify/<notification id>`: a bind link from a notification (redeemBindingLink).
const NOTIFY_ROUTE = "notify";
export interface Route {
  segments: string[];
  path: string;
  /** A malformed percent escape: shown as an unknown address, whatever its first segment. */
  bad: boolean;
  /** The fixed screen the address names, when no saved view's route takes the address. */
  fixed?: ScreenId;
  /** The Settings page the address names. */
  page?: SettingsPageId;
  /** The fixed screen was chosen in the frame: shown whatever saved view has the same route. */
  chosen?: true;
  /** The id in `items/<id>` (one encoded segment), else undefined. */
  item?: string;
  /** The bind-link page (isBindLink): reserved, never a view, an item or an unknown address. */
  bindLink?: true;
  /** The id in `notify/<id>`, else undefined. */
  notify?: string;
}

function fixedOf(s: string[]): Pick<Route, "fixed" | "page"> {
  // `#/overview/...` is what a Table row links to: Home, whatever follows.
  if ((s.length === 1 && s[0] === "") || s[0] === "overview") return { fixed: "overview" };
  if (s.length === 1 && (s[0] === "inbox" || s[0] === "views" || s[0] === "settings")) return { fixed: s[0] };
  const page = s.length === 2 && s[0] === "settings" ? SETTINGS_PAGES.find((p) => p.id === s[1]) : undefined;
  return page ? { fixed: "settings", page: page.id } : {};
}

// The route is the fragment's (`#/overview`), else the path after /console/ (`/console/v/board`,
// `/console/board`: views have real paths, which the API answers with the page).
// The encoded path is split first, then each segment decoded, so an escaped "/" stays inside its segment.
export function routeFromHash(): Route {
  // A bind link is reserved before any other routing: its fragment (the secret notification id)
  // is never read, so it reaches no view parameter, no item, no shown path and no API request.
  if (isBindLink()) return { segments: [""], path: "", bad: false, bindLink: true };
  const segments = consoleSegments();
  if (segments === null) {
    const raw = window.location.hash.replace(/^#\/*/, "") || window.location.pathname.replace(/^\/console\/?/, "");
    return { segments: raw.split("/"), path: raw, bad: true };
  }
  const s = segments.length ? segments : [""];
  const r: Route = { segments: s, path: s.join("/"), bad: false, ...fixedOf(s) };
  // A history entry made by choosing a fixed screen remembers it, so Back, Forward and a reload restore it.
  if (r.fixed !== undefined && (history.state as { screen?: unknown } | null)?.screen === r.fixed) r.chosen = true;
  if (s.length === 2 && s[0] === ITEM_ROUTE && s[1] !== "") r.item = s[1];
  if (s.length === 2 && s[0] === NOTIFY_ROUTE && s[1] !== "") r.notify = s[1];
  return r;
}

/** Write an address of the console: a new history entry, unless it is the one open already. */
export function writeAddress(path: string, screen?: ScreenId): void {
  const state = screen === undefined ? null : { screen };
  const to = path + (path.includes("#") ? "" : window.location.search);
  const here = window.location.pathname + window.location.search + window.location.hash;
  if (to === here) history.replaceState(state, "", to);
  else history.pushState(state, "", to);
}
