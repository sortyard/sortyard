// The view runtime's rules (owner intent I96): what a view spec must hold before the console
// renders it, how a console path names a view and its route parameters, and the one URL each
// binding reads. Pure functions; ViewPage.tsx does the fetching and rendering.
import { CATALOG_ID, REGISTRY } from "../catalog/registry";
import { isValidComponent } from "../catalog/components";
import type { Binding, ConsoleView } from "./api";
import BUILTIN_ROUTES from "./builtin-routes.json";
import GET_OPERATIONS from "./get-operations.json";

export const REFRESH_MIN_SECONDS = 5;
const CATALOG = new Set(REGISTRY.map((e) => e.name));
const PLACEHOLDER = /^\{([A-Za-z_][A-Za-z0-9_]*)\}$/;
/** A relative instant, "{now-24h}": that many hours before each read (sortyard/console/views.py NOW_AGO). */
const NOW_AGO = /^\{now-([1-9][0-9]{0,3})h\}$/;
const NOW_AGO_MAX_HOURS = 8760;
const isObject = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);

/** The template's parameter names, in order ("/projects/{project_id}" → ["project_id"]). */
export const routeParamNames = (route: string): string[] =>
  route
    .split("/")
    .map((s) => PLACEHOLDER.exec(s)?.[1])
    .filter((s): s is string => s !== undefined);

/**
 * Every way a view spec breaks the console's rules, checked against the same catalog the renderer
 * uses (empty when it holds). A component outside the catalog, or one the catalog's schema refuses,
 * keeps the whole view from rendering.
 */
export function viewErrors(spec: unknown): string[] {
  if (!isObject(spec)) return ["the view has no spec"];
  const out: string[] = [];
  if (typeof spec.route !== "string" || !spec.route.startsWith("/")) out.push("route: a console route template");
  if (!Array.isArray(spec.a2ui) || spec.a2ui.length === 0) return [...out, "a2ui: a list of A2UI messages"];
  const surfaces = new Set<string>();
  spec.a2ui.forEach((m, i) => {
    const where = `a2ui/${i}`;
    if (!isObject(m) || m.version !== "1.0") return void out.push(`${where}: an A2UI v1.0 message`);
    const kinds = Object.keys(m).filter((k) => k !== "version");
    if (kinds.length !== 1 || (kinds[0] !== "createSurface" && kinds[0] !== "updateComponents"))
      return void out.push(`${where}: only createSurface and updateComponents`);
    const body = m[kinds[0]];
    if (!isObject(body) || typeof body.surfaceId !== "string") return void out.push(`${where}: a surfaceId`);
    if (kinds[0] === "createSurface") {
      if (body.catalogId !== CATALOG_ID) out.push(`${where}/createSurface: catalogId must be ${CATALOG_ID}`);
      surfaces.add(body.surfaceId);
      // A surface may carry its first components inline: they are held to the catalog the same way.
      if (body.components === undefined) return;
    } else if (!surfaces.has(body.surfaceId))
      out.push(`${where}/updateComponents: surface ${JSON.stringify(body.surfaceId)} is not created first`);
    if (!Array.isArray(body.components)) return void out.push(`${where}/${kinds[0]}: a list of components`);
    body.components.forEach((c, j) => {
      const name = isObject(c) ? c.component : undefined;
      const id = isObject(c) && typeof c.id === "string" ? c.id : `#${j}`;
      if (typeof name !== "string" || !CATALOG.has(name))
        out.push(`${where}/components/${j}: component ${JSON.stringify(name ?? null)} (${id}) is outside the catalog`);
      else if (!isValidComponent(c)) out.push(`${where}/components/${j}: ${name} (${id}) does not match the catalog`);
    });
  });
  const bindings = spec.bindings ?? [];
  if (!Array.isArray(bindings)) return [...out, "bindings: a list"];
  bindings.forEach((b, i) => {
    const where = `bindings/${i}`;
    if (!isObject(b) || typeof b.path !== "string" || !b.path.startsWith("/") || typeof b.operation !== "string")
      out.push(`${where}: a data-model path and an operation`);
    else if (b.params !== undefined && !isObject(b.params)) out.push(`${where}/params: an object`);
    else if (b.refresh_seconds !== undefined && !Number.isInteger(b.refresh_seconds)) out.push(`${where}/refresh_seconds: an integer`);
  });
  return out;
}

/**
 * The bind-link page (src/sortyard/notify/dispatcher.py redemption_link):
 * `<console>/workspaces/<workspace>/notify/links#<notification id>`. The id is a secret carried in
 * the fragment, so this path is reserved before any routing: its fragment is never a console route,
 * so it never becomes a view's route parameter, an item id or any API request target.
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

export interface ViewTarget {
  viewId: string;
  /** The route parameters by name, or (for `v/<view_id>/...`) the positional segments. */
  params?: Record<string, string>;
  positional?: string[];
}

/** Positional route segments named by the view's route template. */
export const paramsFromPositional = (route: string, segments: string[]): Record<string, string> =>
  Object.fromEntries(routeParamNames(route).flatMap((n, i) => (segments[i] === undefined ? [] : [[n, segments[i]]])));

/**
 * The view a console path opens: `v/<view_id>/<route params...>` (positional, in the order of the
 * view's route template) always names that view, as the navigation links every view; any other
 * path matching a listed view's own route (`board` → the view whose route is /board) opens that
 * view. Null when the path names no view.
 */
export function viewTarget(segments: string[], views: readonly { id: string; spec: Pick<ConsoleView["spec"], "route"> }[]): ViewTarget | null {
  // A saved route under /v/ never shadows the canonical path of a view.
  if (segments[0] === "v" && segments.length >= 2 && segments[1] !== "") {
    return { viewId: segments[1], positional: segments.slice(2) };
  }
  // The most specific route wins: segment by segment, a literal beats a parameter, so a saved
  // /projects/summary is not taken by a built-in /projects/{project_id}. Equal routes keep list order.
  let best: { target: ViewTarget; literals: boolean[] } | null = null;
  for (const v of views) {
    const parts = typeof v.spec?.route === "string" ? v.spec.route.split("/").slice(1) : [];
    if (parts.length === 0 || parts.length !== segments.length) continue;
    const params: Record<string, string> = {};
    const literals: boolean[] = [];
    const ok = parts.every((p, i) => {
      const name = PLACEHOLDER.exec(p)?.[1];
      literals.push(!name);
      if (!name) return p === segments[i];
      params[name] = segments[i];
      return segments[i] !== "";
    });
    if (!ok) continue;
    const i = best ? literals.findIndex((l, k) => l !== best!.literals[k]) : 0;
    if (!best || (i >= 0 && literals[i])) best = { target: { viewId: v.id, params }, literals };
  }
  return best?.target ?? null;
}

const BUILTIN = Object.entries(BUILTIN_ROUTES).map(([id, route]) => ({ id, spec: { route } }));
/**
 * Whether a path is a view's as far as the console knows without the workspace's list: it names one
 * outright, or takes the route of a view Sortyard ships (builtin-routes.json, written by
 * console/scripts/operations.py).
 */
export const isKnownViewPath = (segments: string[]): boolean => viewTarget(segments, BUILTIN) !== null;

export class BindingError extends Error {}

/**
 * The URL a binding reads: its GET operation's path with the workspace and the binding's params
 * (literals, "{name}" taken from the route parameters, or "{now-<hours>h}": that long before now)
 * filled in; params the path does not take
 * go in the query string. Throws BindingError when the binding names no GET operation or a route
 * parameter the page does not have.
 */
export function bindingUrl(b: Binding, workspaceId: string, routeParams: Record<string, string>, now: () => number = Date.now): string {
  const ops = GET_OPERATIONS as Record<string, string>;
  const template = Object.hasOwn(ops, b.operation) ? ops[b.operation] : undefined;
  if (!template) throw new BindingError(`${b.operation} is not an operation the console can read`);
  const values: Record<string, string> = { workspace_id: workspaceId };
  for (const [k, v] of Object.entries(b.params ?? {})) {
    if (k === "workspace_id") throw new BindingError("the workspace is never a binding parameter");
    // "{now-<hours>h}" is filled at each read, so a refreshing binding keeps its window current.
    const ago = typeof v === "string" ? NOW_AGO.exec(v)?.[1] : undefined;
    if (ago !== undefined) {
      if (Number(ago) > NOW_AGO_MAX_HOURS) throw new BindingError(`${v} is more than ${NOW_AGO_MAX_HOURS} hours`);
      values[k] = new Date(now() - Number(ago) * 3_600_000).toISOString();
      continue;
    }
    const ref = typeof v === "string" ? PLACEHOLDER.exec(v)?.[1] : undefined;
    if (ref !== undefined && !Object.hasOwn(routeParams, ref)) throw new BindingError(`the route has no parameter ${ref}`);
    values[k] = ref !== undefined ? routeParams[ref] : String(v);
  }
  const used = new Set<string>();
  const path = template.replace(/\{([^}]+)\}/g, (_, name: string) => {
    if (!Object.hasOwn(values, name)) throw new BindingError(`${b.operation} needs its parameter ${name}`);
    used.add(name);
    // A dot segment ("." or "..", also when percent-encoded) would let the browser resolve the
    // request to another path than the named operation's, so such a value is never sent.
    if (values[name] === "" || /^(\.|%2e){1,2}$/i.test(values[name]))
      throw new BindingError(`${b.operation}: ${JSON.stringify(values[name])} is not a value for ${name}`);
    return encodeURIComponent(values[name]);
  });
  const query = new URLSearchParams(Object.entries(values).filter(([k]) => !used.has(k))).toString();
  return query ? `${path}?${query}` : path;
}

/** The most pages of one list a binding reads at each read (MAX_PAGES × the API's page size). */
export const MAX_PAGES = 20;

/** The URL of the page after `cursor` of a list read at `url` (its other query values kept). */
export function pageUrl(url: string, cursor: string): string {
  const at = url.indexOf("?");
  const query = new URLSearchParams(at < 0 ? "" : url.slice(at + 1));
  query.set("cursor", cursor);
  return `${at < 0 ? url : url.slice(0, at)}?${query.toString()}`;
}

/** What a view is given of an answer: a reviewer's words (getItemFindings) stay out of it, for a
 * view may put any field it reads in a link's address. The item's page and the Inbox show them. */
export function withoutWords(operation: string, value: unknown): unknown {
  if (operation !== "getItemFindings") return value;
  const WORDS = ["key", "file", "text", "reason"];
  const strip = (v: unknown): unknown =>
    Array.isArray(v) ? v.map(strip) : isObject(v) ? Object.fromEntries(Object.entries(v).filter(([k]) => !(("index" in v || "round" in v) && WORDS.includes(k))).map(([k, each]) => [k, strip(each)])) : v;
  return strip(value);
}

const isPage = (v: unknown): v is { items: unknown[]; next_cursor?: unknown } => isObject(v) && Array.isArray(v.items);

/**
 * A binding's whole answer: a list operation's answer ({items, next_cursor}) is read page after
 * page through next_cursor, so the data model holds every item, not the first page's. After
 * `maxPages` pages (MAX_PAGES unless the viewer asked for more) the answer keeps the last
 * next_cursor, which the page shows as rows not read, and from which the viewer can read on
 * (readMorePages). `read.pages` counts the pages it read. `onPage` is given the rows read so far
 * after each page that another one follows; the whole answer is only ever the returned one.
 */
export async function readAllPages(
  url: string,
  get: (url: string) => Promise<unknown>,
  maxPages: number = MAX_PAGES,
  read: { pages: number } = { pages: 0 },
  onPage?: (soFar: unknown) => void,
): Promise<unknown> {
  const first = await get(url);
  if (!isPage(first)) return first;
  read.pages++;
  return readOn(url, get, first, [...first.items], first.next_cursor, maxPages - 1, read, onPage);
}

/**
 * The answer `prev` (a list read at `url` that stopped at its page limit) with up to `maxPages`
 * more pages read on from its retained next_cursor, through the same GET read: its rows first,
 * then the new ones, and the last next_cursor kept again when the list goes on. `read.pages`
 * counts the pages it read.
 */
export async function readMorePages(
  url: string,
  get: (url: string) => Promise<unknown>,
  prev: unknown,
  maxPages: number = MAX_PAGES,
  read: { pages: number } = { pages: 0 },
): Promise<unknown> {
  if (!isPage(prev)) return prev;
  return readOn(url, get, prev, [...prev.items], prev.next_cursor, maxPages, read);
}

async function readOn(
  url: string,
  get: (url: string) => Promise<unknown>,
  first: object,
  items: unknown[],
  next: unknown,
  pagesLeft: number,
  // How many pages this call read (the caller's count of pages a refresh reads again).
  read: { pages: number } = { pages: 0 },
  onPage?: (soFar: unknown) => void,
): Promise<unknown> {
  for (let left = pagesLeft; typeof next === "string" && next !== "" && left > 0; left--) {
    onPage?.({ ...first, items: [...items], next_cursor: next });
    const page = await get(pageUrl(url, next));
    if (!isPage(page)) throw new BindingError("a later page of the list is not a list");
    items.push(...page.items);
    next = page.next_cursor;
    read.pages++;
  }
  return { ...first, items, next_cursor: typeof next === "string" && next !== "" ? next : null };
}

/** Whether an answer is a list with more items than were read (its next_cursor is still set). */
export const truncated = (v: unknown): boolean => isPage(v) && typeof v.next_cursor === "string" && v.next_cursor !== "";

/** A binding's refresh period in ms, never under the minimum; null when it does not refresh. */
export const refreshMs = (b: Binding): number | null =>
  typeof b.refresh_seconds === "number" ? Math.max(REFRESH_MIN_SECONDS, b.refresh_seconds) * 1000 : null;
