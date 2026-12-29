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
// A fixed screen's own address is under `/console/v/-/`: `v/<view_id>` names a view outright, whatever
// routes are saved, and no view's id is "-" (sortyard.console.views VIEW_ID), so it takes no view's
// address. The Inbox's is `/console/inbox`, which no saved view's route takes either (such a view opens
// at `/console/v/<view_id>`), and `/console/` is Home's in the same way. `/console/settings` and
// `/console/views` open the same screens, unless a saved view's route takes them, as it always could;
// so does `/console/-/settings`, their own address before.
const FIXED = ["v", "-"];
const FIXED_BEFORE = "-";
const SEGMENT: Record<ScreenId, string> = { overview: "home", inbox: "inbox", views: "views", settings: "settings" };
const MERGED = "merged";
export const screenPath = (id: ScreenId, page?: SettingsPageId): string =>
  id === "inbox" ? "/console/inbox" : `/console/${FIXED.join("/")}/${SEGMENT[id]}${page ? `/${page}` : ""}`;

// An internal Link renders as `#/<route>` (text.tsx routeHref). `#/items/<id>` (the schema's
// `/items/{id}`, what a Board card links to) is the item destination.
const ITEM_ROUTE = "items";
// The item screen's pages: the timeline at the item's own address, the log at `items/<id>/log`, and
// what it asks a person at `items/<id>/ask`.
export type ItemTab = "timeline" | "log" | "ask";
export const itemPath = (id: string, tab: ItemTab = "timeline"): string =>
  `/console/${ITEM_ROUTE}/${encodeURIComponent(id)}${tab === "timeline" ? "" : `/${tab}`}`;
/** What one project merged in the last days, under Home. */
export const mergedPath = (project: string): string => `${screenPath("overview")}/${MERGED}/${encodeURIComponent(project)}`;
/** One item's ask, under the Inbox. */
export const askPath = (id: string): string => `${screenPath("inbox")}/${encodeURIComponent(id)}`;
/** The Inbox over every project, whatever the project picker says: what Home counts. */
export const everyAskPath = (mine = true): string => `${screenPath("inbox")}?${mine ? "" : "mine=no&"}project=`;
/** The address open now is such an Inbox. */
export const isEveryAsk = (): boolean => {
  const { fixed, ask } = routeFromHash();
  return fixed === "inbox" && ask === undefined && new URLSearchParams(window.location.search).get("project") === "";
};
// `notify/<notification id>`: a bind link from a notification (redeemBindingLink).
const NOTIFY_ROUTE = "notify";
export interface Route {
  segments: string[];
  path: string;
  /** An unknown address whatever views are saved: a malformed percent escape, or no fixed screen under `v/-/`. */
  bad: boolean;
  /** The fixed screen the address names: always (`own`), else when no saved view's route takes the address. */
  fixed?: ScreenId;
  /** The Settings page the address names. */
  page?: SettingsPageId;
  /** The item whose ask the address names, under the Inbox. */
  ask?: string;
  /** The project whose merges the address names, under Home. */
  merged?: string;
  /** The address is the fixed screen's own (screenPath). */
  own?: true;
  /** The id in `items/<id>`, `items/<id>/log` or `items/<id>/ask` (one encoded segment), else undefined. */
  item?: string;
  /** The tab of that item's screen. */
  tab?: ItemTab;
  /** The bind-link page (isBindLink): reserved, never a view, an item or an unknown address. */
  bindLink?: true;
  /** The id in `notify/<id>`, else undefined. */
  notify?: string;
}

function namedScreen(s: string[]): Pick<Route, "fixed" | "page" | "ask"> {
  if (s.length === 1 && (s[0] === "inbox" || s[0] === "views" || s[0] === "settings")) return { fixed: s[0] };
  if (s.length === 2 && s[0] === "inbox" && s[1] !== "") return { fixed: "inbox", ask: s[1] };
  const page = s.length === 2 && s[0] === "settings" ? SETTINGS_PAGES.find((p) => p.id === s[1]) : undefined;
  return page ? { fixed: "settings", page: page.id } : {};
}
/** The screen named after a prefix (screenPath), where Home has a segment too. */
function prefixedScreen(s: string[]): Pick<Route, "fixed" | "page" | "ask" | "merged"> {
  if (s[0] !== SEGMENT.overview) return namedScreen(s);
  if (s.length === 1) return { fixed: "overview" };
  return s.length === 3 && s[1] === MERGED && s[2] !== "" ? { fixed: "overview", merged: s[2] } : {};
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
  const path = s.join("/");
  if (FIXED.every((f, i) => s[i] === f)) {
    const screen = prefixedScreen(s.slice(FIXED.length));
    return { segments: s, path, bad: screen.fixed === undefined, own: true, ...screen };
  }
  // `#/overview/...` is what a Table row links to: Home, whatever follows.
  const root = s.length === 1 && s[0] === "";
  const home = root || s[0] === "overview";
  const screen = home ? { fixed: "overview" as const } : s[0] === FIXED_BEFORE ? prefixedScreen(s.slice(1)) : namedScreen(s);
  const r: Route = { segments: s, path, bad: false, ...screen };
  if (root || (r.fixed === "inbox" && s[0] === SEGMENT.inbox)) r.own = true;
  const tab = s.length === 2 ? "timeline" : s.length === 3 && (s[2] === "log" || s[2] === "ask") ? s[2] : undefined;
  if (s[0] === ITEM_ROUTE && s[1] && tab) {
    r.item = s[1];
    r.tab = tab;
  }
  if (s.length === 2 && s[0] === NOTIFY_ROUTE && s[1] !== "") r.notify = s[1];
  return r;
}

/** Write an address of the console: a new history entry, unless it is the one open already. */
export function writeAddress(path: string): void {
  const here = window.location.pathname + window.location.search + window.location.hash;
  if (path !== here) history.pushState(null, "", path);
}
