import { useEffect, useRef, useState, type ReactNode } from "react";
import { Badge } from "../components/ui/badge";
import { InertText } from "../catalog/text";
import { Settings } from "../settings/Settings";
import { listViews, type ConsoleView } from "../views/api";
import { consoleSegments, paramsFromPositional, routeParamNames, viewTarget } from "../views/runtime";
import { ViewPage } from "../views/ViewPage";
import { NAV_ITEMS } from "./nav-items";
import {
  PROJECT_KEY,
  THEME_KEY,
  Unauthorized,
  fetchProjects,
  type ItemProject,
  type Session,
} from "./session";

export function initialTheme(): "light" | "dark" {
  return localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light";
}

// An internal Link renders as `#/<view>/...` (text.tsx routeHref); the first segment names a nav view.
// A malformed percent escape is shown as typed and has no view: `bad` keeps the failure, so a
// recognised prefix (`#/overview/%`) does not open a view. `#/items/<id>` (the schema's `/items/{id}`,
// what a Board card links to) is the item destination; `#/overview/...` stays the Overview, so a
// Table row link there keeps showing the Overview.
const ITEM_ROUTE = "items";
const BOARD_ROUTE = "/board/{project_id}";
// The roles getView admits (openapi.json getView security); any other token cannot open a view.
const VIEW_ROLES = ["admin", "operator", "viewer"];
interface Route {
  segments: string[];
  path: string;
  bad: boolean;
  /** A fixed screen chosen in the navigation: shown whatever saved view the console root is. */
  screen?: string;
  /** The id in `items/<id>` (one encoded segment), else undefined. */
  item?: string;
}
// The route is the fragment's (`#/overview`), else the path after /console/ (`/console/v/board`,
// `/console/board`: views have real paths, which the API answers with the page).
// The encoded path is split first, then each segment decoded, so an escaped "/" stays inside its segment.
export function routeFromHash(): Route {
  const segments = consoleSegments();
  if (segments === null) {
    const raw = window.location.hash.replace(/^#\/*/, "") || window.location.pathname.replace(/^\/console\/?/, "");
    return { segments: raw.split("/"), path: raw, bad: true };
  }
  const s = segments.length ? segments : [""];
  const path = s.join("/");
  // A history entry made by choosing a fixed screen remembers it, so Back and Forward restore it.
  const saved: unknown = (history.state as { screen?: unknown } | null)?.screen;
  const screen = path === "" && typeof saved === "string" && NAV_ITEMS.some((n) => n.id === saved) ? saved : undefined;
  // `items/<id>`: one encoded segment after `items` (an escaped "/" stays in the id).
  const item = s.length === 2 && s[0] === ITEM_ROUTE && s[1] !== "" ? s[1] : undefined;
  const r: Route = { segments: s, path, bad: false };
  if (screen !== undefined) r.screen = screen;
  if (item !== undefined) r.item = item;
  return r;
}
// Leaving a route: the fragment is dropped and a view's path goes back to the console's root.
// A fixed screen chosen in the navigation is kept in the entry's state.
// A path with a fragment (`/console/#/v/...`) keeps the query before its fragment.
function clearRoute(path?: string, screen?: string) {
  const root = window.location.pathname.startsWith("/console/") ? "/console/" : window.location.pathname;
  history.pushState(screen === undefined ? null : { screen }, "", withQuery(path ?? root));
}
// A segment the API refuses in a /console/ path once decoded (api.py console_file).
export const refusedInPath = (segment: string) =>
  /[%\\\0]/.test(segment) || segment.split("/").includes("..");
// The URL of a view with its route parameters: a path (`/console/v/<view>/<param>...`) unless the
// API would refuse that path once decoded, then the fragment route (`/console/#/v/...`), which the
// API never sees, so reloading or sharing it opens the same view.
export function viewUrl(viewId: string, params: string[]): string {
  const tail = ["v", viewId, ...params].map((s, i) => (i ? encodeURIComponent(s) : s)).join("/");
  return [viewId, ...params].some(refusedInPath) ? `/console/#/${tail}` : `/console/${tail}`;
}
// A console URL with the page's query kept before its fragment (`/console/?q#/v/...`).
export function withQuery(url: string): string {
  const [base, fragment] = url.split(/#(.*)/s, 2);
  return base + window.location.search + (fragment === undefined ? "" : `#${fragment}`);
}
// An item destination belongs to the Overview in the navigation.
const viewOf = (r: Route) =>
  r.bad ? undefined : NAV_ITEMS.find((n) => n.id === (r.item !== undefined ? "overview" : r.segments[0]));

export function Shell({
  session,
  onSignOut,
  children,
}: {
  session: Session;
  onSignOut: () => void;
  children?: ReactNode;
}) {
  const [theme, setTheme] = useState(initialTheme);
  const [projects, setProjects] = useState<ItemProject[]>([]);
  const [projectsFailed, setProjectsFailed] = useState(false);
  const contentRef = useRef<HTMLElement>(null);
  const [active, setActive] = useState(NAV_ITEMS[0].id);
  const [route, setRoute] = useState(routeFromHash);
  const [project, setProject] = useState(sessionStorage.getItem(PROJECT_KEY) ?? "");
  const [views, setViews] = useState<ConsoleView[]>([]);
  const [viewsFailed, setViewsFailed] = useState(false);
  // Until listViews settles, a path cannot be told apart from a saved route, so none is opened.
  const [viewsSettled, setViewsSettled] = useState(false);

  // The navigation lists the workspace's views (listViews); a failed list leaves the fixed screens.
  useEffect(() => {
    let live = true;
    listViews(session.workspace_id).then(
      (v) => {
        if (!live) return;
        if (Array.isArray(v)) setViews(v);
        setViewsSettled(true);
      },
      (e) => {
        if (!live || e instanceof Unauthorized) return;
        setViewsFailed(true);
        setViewsSettled(true);
      },
    );
    return () => {
      live = false;
    };
  }, [session.workspace_id]);

  // Following an internal link: a route whose first segment is a view opens it; any other route
  // is reported below, not silently ignored.
  useEffect(() => {
    const onHash = () => {
      const r = routeFromHash();
      // An event that names no route (a late hashchange after the fragment was dropped) keeps
      // the fixed screen chosen in the navigation instead of reopening the console root.
      setRoute((prev) => (prev.screen !== undefined && !r.bad && r.path === "" ? prev : r));
      const view = r.screen ?? viewOf(r)?.id;
      if (view) setActive(view);
    };
    window.addEventListener("hashchange", onHash);
    window.addEventListener("popstate", onHash);
    onHash();
    return () => {
      window.removeEventListener("hashchange", onHash);
      window.removeEventListener("popstate", onHash);
    };
  }, []);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", theme === "dark");
    localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  const [projectsAttempt, setProjectsAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    setProjectsFailed(false);
    fetchProjects(session.workspace_id).then(
      (p) => {
        if (!live) return;
        setProjects(p);
        // A remembered project that is no longer listed (no items, or out of scope) is dropped,
        // and a board opened for it by the home restored below is left for the Overview. A board
        // URL opened directly names its project: an empty project is not listed (the list holds
        // only projects with items), and its empty board is shown, the picker naming it.
        const kept = sessionStorage.getItem(PROJECT_KEY);
        const fromUrl = kept !== null && routeProjectRef.current === kept && homeRestoredRef.current !== kept;
        if (kept && !fromUrl && !p.some((x) => x.project_id === kept)) {
          pick("");
          if (routeProjectRef.current === kept) leaveProjectRoute();
        }
      },
      (e) => {
        if (!live) return;
        // A 401 for the current token already signed out (apiGet); a stale one changes nothing.
        if (!(e instanceof Unauthorized)) setProjectsFailed(true);
      },
    );
    return () => {
      live = false;
    };
  }, [session.workspace_id, projectsAttempt]);

  function pick(id: string) {
    setProject(id);
    if (id) sessionStorage.setItem(PROJECT_KEY, id);
    else sessionStorage.removeItem(PROJECT_KEY);
  }

  // The board of a project: the saved view routed `/board/{project_id}`, else the built-in `board`.
  // Its URL is a path (`/console/v/board/<id>`) unless the API would refuse that path once decoded
  // (api.py console_file: a `..` segment, `\`, NUL; a `%` may decode to any of them), as a project id
  // such as `team/../project` would be: that board is the fragment route (`/console/#/v/board/<id>`),
  // which the API never sees, so reloading or sharing it opens the same board.
  // There is no board (null) for a role getView refuses (VIEW_ROLES: a conductor or grooming-agent
  // token can pick a project but not open a view), nor when no listed view is routed
  // `/board/{project_id}` and the workspace's view `board` has replaced the built-in with another
  // route (opening it would read the project id as that route's parameter): the screen stays.
  // Nor is there one when listViews failed: whether the workspace's view `board` is the built-in is
  // then unknown, and a replaced one would read the project id as its own parameter.
  const boardPath = (id: string): string | null => {
    if (!VIEW_ROLES.includes(session.role) || viewsFailed) return null;
    const routed = views.find((v) => v.spec?.route === BOARD_ROUTE)?.id;
    if (routed !== undefined) return viewUrl(routed, [id]);
    const own = views.find((v) => v.id === "board");
    if (own !== undefined && own.spec?.route !== BOARD_ROUTE) return null;
    return viewUrl("board", [id]);
  };

  // Leaving a view that reads one project (its board) for the Overview, as the navigation does.
  function leaveProjectRoute() {
    const overview = NAV_ITEMS[0].id;
    setActive(overview);
    setRoute({ segments: [""], path: "", bad: false, screen: overview });
    clearRoute(undefined, overview);
  }

  // Picking a project opens its board (DESIGN §6 view 1), the console's home once a project is
  // picked. "All projects" leaves a view that reads one project (its board stops reading it) for
  // the Overview; any other screen stays as it is.
  function choose(id: string) {
    pick(id);
    if (!id) {
      if (routeProject !== undefined) {
        leaveProjectRoute();
        contentRef.current?.focus();
      }
      return;
    }
    // Until listViews settles, whether the workspace's views take the board is unknown: the board
    // opens once they are known (the effect below), not as if none were saved.
    if (!viewsSettled) {
      pendingBoardRef.current = { id, route };
      return;
    }
    openBoard(id);
  }

  function openBoard(id: string) {
    const board = boardPath(id);
    if (board === null) return;
    clearRoute(board);
    setRoute(routeFromHash());
    contentRef.current?.focus();
  }
  // The project picked before listViews settled, whose board opens once it has, and the route it
  // was picked on: any navigation since (a new route) drops it, so it never replaces that screen.
  const pendingBoardRef = useRef<{ id: string; route: typeof route } | null>(null);

  // A fixed screen chosen in the navigation is shown as chosen. Otherwise `/v/<view_id>` opens that
  // view, a saved view's route (`/settings`, `/`) opens that view before a fixed screen of the same
  // path, and a fixed screen's own path opens it only when no saved route takes it.
  const chosen = route.screen === undefined ? undefined : NAV_ITEMS.find((n) => n.id === route.screen);
  // `/v/<view_id>` names its view outright, so it never waits for the navigation's list.
  const canonical = route.segments[0] === "v" && route.segments.length >= 2 && route.segments[1] !== "";
  const pending = !chosen && !route.bad && !viewsSettled && !canonical;
  const target = route.bad || chosen || pending ? null : viewTarget(route.segments, views);
  const fixed = chosen ?? (target || pending ? undefined : viewOf(route));
  const noView = !pending && route.path !== "" && !fixed && !target;
  // A view's navigation entry carries the route parameters the shell knows (project_id: the
  // project picked above); one whose route needs a parameter the shell lacks cannot be opened here.
  const navPath = (v: ConsoleView): string | null => {
    const names = typeof v.spec?.route === "string" ? routeParamNames(v.spec.route) : [];
    const known: Record<string, string> = project ? { project_id: project } : {};
    if (!names.every((n) => Object.hasOwn(known, n))) return null;
    return viewUrl(v.id, names.map((n) => known[n]));
  };
  // The project the open view reads (its route's project_id), else undefined. The picker follows
  // it, so Back and Forward between two boards never leave the picker naming the other project.
  const targetRoute = target
    ? views.find((v) => v.id === target.viewId)?.spec?.route ?? (target.viewId === "board" && viewsSettled && !viewsFailed ? BOARD_ROUTE : undefined)
    : undefined;
  const targetParams = target
    ? target.params ?? (typeof targetRoute === "string" ? paramsFromPositional(targetRoute, target.positional ?? []) : {})
    : {};
  const routeProject = Object.hasOwn(targetParams, "project_id") && targetParams.project_id !== "" ? targetParams.project_id : undefined;
  const routeProjectRef = useRef(routeProject);
  // Until listViews settles, `/v/board/<x>` may be a saved view `board` with another route, whose
  // parameter is not a project: the built-in's route is assumed only once no saved view replaces it,
  // never when the list failed (a replaced `board` would save its own parameter as the project).
  // The project whose board the console root was sent to (the remembered pick), not a URL's.
  const homeRestoredRef = useRef<string | null>(null);
  routeProjectRef.current = routeProject;
  useEffect(() => {
    if (routeProject !== undefined && routeProject !== sessionStorage.getItem(PROJECT_KEY)) pick(routeProject);
  }, [routeProject]);

  // Returning to the console root with a project still picked (this session) opens its board,
  // the console's home once a project is picked. Once, when the views are known; the root entry
  // is replaced, so Back does not return to it.
  const homeOpened = useRef(false);
  useEffect(() => {
    if (!viewsSettled || homeOpened.current) return;
    homeOpened.current = true;
    const waiting = pendingBoardRef.current;
    pendingBoardRef.current = null;
    if (waiting !== null) {
      if (waiting.id === sessionStorage.getItem(PROJECT_KEY) && waiting.route === route) openBoard(waiting.id);
      return;
    }
    const r = routeFromHash();
    const kept = sessionStorage.getItem(PROJECT_KEY);
    const board = kept ? boardPath(kept) : null;
    if (!kept || board === null || r.bad || r.path !== "" || r.screen !== undefined) return;
    homeRestoredRef.current = kept;
    history.replaceState(null, "", withQuery(board));
    setRoute(routeFromHash());
  }, [viewsSettled]);

  // `items/<id>` is the item destination a Board card links to, unless a saved view's route takes it.
  const itemId = noView || target || chosen ? undefined : route.item;

  return (
    <div className="flex min-h-screen flex-col md:flex-row bg-slate-50 text-slate-900 dark:bg-slate-900 dark:text-slate-100">
      <aside className="flex w-full shrink-0 flex-col md:w-56 gap-4 border-r border-slate-200 bg-white p-4 dark:border-slate-700 dark:bg-slate-800">
        <div className="text-lg font-semibold">Sortyard</div>
        <nav aria-label="Main" className="flex flex-col gap-1">
          {NAV_ITEMS.map((n) => (
            <button
              key={n.id}
              onClick={() => {
                setActive(n.id);
                // Choosing a view leaves a stale fragment or view path (and its no-view state) behind.
                setRoute({ segments: [""], path: "", bad: false, screen: n.id });
                if (window.location.hash || window.location.pathname.startsWith("/console/") && window.location.pathname !== "/console/") clearRoute(undefined, n.id);
                else history.replaceState({ screen: n.id }, "", window.location.href);
                contentRef.current?.focus();
              }}
              aria-current={active === n.id && !noView && !target ? "page" : undefined}
              className="rounded px-2 py-1 text-left hover:bg-slate-100 dark:hover:bg-slate-700"
            >
              {n.label}
            </button>
          ))}
          {views.length > 0 && <div className="mt-2 text-xs uppercase text-slate-500 dark:text-slate-400">Views</div>}
          {views.map((v) => {
            const path = navPath(v);
            return (
            <button
              key={v.id}
              disabled={path === null}
              title={path === null ? "Pick a project to open this view" : undefined}
              onClick={() => {
                if (path === null) return;
                clearRoute(path);
                setRoute(routeFromHash());
                contentRef.current?.focus();
              }}
              aria-current={target?.viewId === v.id ? "page" : undefined}
              className="rounded px-2 py-1 text-left hover:bg-slate-100 disabled:opacity-50 dark:hover:bg-slate-700"
            >
              {v.title || v.id}
            </button>
            );
          })}
          {viewsFailed && <span className="text-xs text-slate-500 dark:text-slate-400">Views could not be listed.</span>}
        </nav>
        <div className="mt-auto flex flex-col gap-2 text-sm">
          <div>
            Role: <Badge>{session.role}</Badge>
          </div>
          <div>
            Workspace: <span data-testid="workspace" className="break-all">{session.workspace_id}</span>
          </div>
          <button onClick={() => setTheme(theme === "dark" ? "light" : "dark")} className="rounded border px-2 py-1">
            {theme === "dark" ? "Light theme" : "Dark theme"}
          </button>
          <button onClick={onSignOut} className="rounded border px-2 py-1">
            Sign out
          </button>
        </div>
      </aside>
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex min-w-0 flex-wrap items-center gap-2 border-b border-slate-200 bg-white px-3 py-3 md:px-6 dark:border-slate-700 dark:bg-slate-800">
          <label htmlFor="project-picker">Project</label>
          <select
            id="project-picker"
            value={project}
            onChange={(e) => choose(e.target.value)}
            className="min-w-0 max-w-full rounded border border-slate-300 px-2 py-1 text-slate-900 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100"
          >
            <option value="">All projects</option>
            {projects.map((p) => (
              <option key={p.project_id} value={p.project_id}>
                {p.project_id}
              </option>
            ))}
            {project && !projects.some((p) => p.project_id === project) ? (
              <option key={`unlisted:${project}`} value={project}>
                {project}
              </option>
            ) : null}
          </select>
          {projectsFailed && (
            <span role="alert" className="text-sm text-red-600 dark:text-red-400">
              Sortyard is unavailable.
            </span>
          )}
          {projectsFailed && (
            <button onClick={() => setProjectsAttempt((n) => n + 1)} className="rounded border px-2 py-1 text-sm">
              Retry
            </button>
          )}
        </header>
        <main className="flex-1 p-3 md:p-6">
          {noView && (
            <p role="status" className="mb-3 text-sm text-slate-600 dark:text-slate-300">
              No view at <span>{"/" + route.path}</span>.
            </p>
          )}
          <section
            ref={contentRef}
            tabIndex={-1}
            id={target ? `view-${target.viewId}` : active}
            aria-label={target ? (views.find((v) => v.id === target.viewId)?.title ?? target.viewId) : NAV_ITEMS.find((n) => n.id === active)?.label}
            className="outline-none"
          >
            {pending ? (
              <p role="status">Loading…</p>
            ) : noView ? null : target ? (
              // A different view (or workspace) is a new page: nothing loaded for the previous one is shown,
              // and its surface never reads with the new route's parameters.
              <ViewPage key={`${session.workspace_id} ${target.viewId}`} workspaceId={session.workspace_id} target={target} />
            ) : itemId !== undefined ? (
              <div className="flex flex-col gap-2">
                <h1 className="text-xl font-semibold">
                  Item <span className="break-all"><InertText value={itemId} /></span>
                </h1>
                <a href="#/overview" className="text-sm underline">
                  Back to Overview
                </a>
              </div>
            ) : active === "settings" ? (
              <Settings session={session} />
            ) : (
              children
            )}
          </section>
        </main>
      </div>
    </div>
  );
}
