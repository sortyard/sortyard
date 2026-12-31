// The console's addresses: what each names, and the paths the frame writes.
import { SETTINGS_PAGES, type SettingsPageId } from "../settings/pages";
import { consoleSegments, isBindLink } from "./address";

export type ScreenId = "overview" | "inbox" | "board" | "settings";
export const SCREEN_LABELS: Record<ScreenId, string> = { overview: "Home", inbox: "Inbox", board: "Board", settings: "Settings" };
// The addresses the frame writes: `/console/inbox`, `/console/board`, and Home's and Settings' under
// `/console/v/-/`. `/console/`, `/console/settings` and `/console/-/settings` open them too.
const FIXED = ["v", "-"];
const FIXED_BEFORE = "-";
const HOME = "home";
const MERGED = "merged";
export const screenPath = (id: ScreenId, page?: SettingsPageId): string =>
  id === "inbox" || id === "board" ? `/console/${id}` : `/console/${FIXED.join("/")}/${id === "overview" ? HOME : id}${page ? `/${page}` : ""}`;

const ITEM_ROUTE = "items";
// The first segment of each address a classic view had, `v/<view>` and their list's included, and of
// Home's own before (`#/overview`): they open Home. A view of one item was at `items/<id>/decisions`.
const OLD_VIEWS = new Set(["v", "views", "overview", "chains", "decisions", "delivery", "evals", "pickup", "projects", "requests", "runs", "throughput"]);
const isOldView = (s: string[]): boolean => OLD_VIEWS.has(s[0]) || (s[0] === ITEM_ROUTE && s.length === 3 && s[2] === "decisions");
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
  /** A malformed percent escape, or no screen under `v/-/`. */
  bad: boolean;
  /** The screen the address names. */
  fixed?: ScreenId;
  /** The Settings page the address names. */
  page?: SettingsPageId;
  /** The item whose ask the address names, under the Inbox. */
  ask?: string;
  /** The project whose merges the address names, under Home. */
  merged?: string;
  /** The project of an address the Board had (`board/<project>`). */
  boardOf?: string;
  /** The id in `items/<id>`, `items/<id>/log` or `items/<id>/ask` (one encoded segment), else undefined. */
  item?: string;
  /** The tab of that item's screen. */
  tab?: ItemTab;
  /** The bind-link page (isBindLink): reserved, never an item or an unknown address. */
  bindLink?: true;
  /** The id in `notify/<id>`, else undefined. */
  notify?: string;
}

function namedScreen(s: string[]): Pick<Route, "fixed" | "page" | "ask" | "boardOf"> {
  if (s.length === 1 && (s[0] === "inbox" || s[0] === "board" || s[0] === "settings")) return { fixed: s[0] };
  if (s.length === 2 && s[0] === "board" && s[1] !== "") return { fixed: "board", boardOf: s[1] };
  if (s.length === 2 && s[0] === "inbox" && s[1] !== "") return { fixed: "inbox", ask: s[1] };
  const page = s.length === 2 && s[0] === "settings" ? SETTINGS_PAGES.find((p) => p.id === s[1]) : undefined;
  return page ? { fixed: "settings", page: page.id } : {};
}
/** The screen named after a prefix (screenPath), where Home has a segment too, and the list of classic views had one. */
function prefixedScreen(s: string[]): Pick<Route, "fixed" | "page" | "ask" | "merged"> {
  if (s.length === 1 && (s[0] === HOME || s[0] === "views")) return { fixed: "overview" };
  if (s[0] !== HOME) return namedScreen(s);
  return s.length === 3 && s[1] === MERGED && s[2] !== "" ? { fixed: "overview", merged: s[2] } : {};
}

// The route is the fragment's (`#/items/<id>`), else the path after /console/, which the API answers with the page.
// The encoded path is split first, then each segment decoded, so an escaped "/" stays inside its segment.
export function routeFromHash(): Route {
  // A bind link is reserved before any other routing: its fragment (the secret notification id)
  // is never read, so it reaches no item, no shown path and no API request.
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
    return { segments: s, path, bad: screen.fixed === undefined, ...screen };
  }
  // The Board was a view: its address as one (`v/board/<project>`) opens it still.
  const named = s[0] === FIXED_BEFORE ? prefixedScreen(s.slice(1)) : namedScreen(s[0] === "v" && s[1] === "board" ? s.slice(1) : s);
  const home = named.fixed === undefined && ((s.length === 1 && s[0] === "") || isOldView(s));
  const r: Route = { segments: s, path, bad: false, ...(home ? { fixed: "overview" } : named) };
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
