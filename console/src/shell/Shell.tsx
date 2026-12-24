import { useEffect, useRef, useState, type ReactNode } from "react";
import { Badge } from "../components/ui/badge";
import { InertText } from "../catalog/text";
import { NotifyLink } from "../settings/Notifications";
import { Settings } from "../settings/Settings";
import { listViews, type ConsoleView } from "../views/api";
import { consoleSegments, isBindLink, paramsFromPositional, routeParamNames, viewTarget } from "../views/runtime";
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
// `notify/<notification id>`: a bind link from a notification (redeemBindingLink).
const NOTIFY_ROUTE = "notify";
interface Route {
  segments: string[];
  path: string;
  bad: boolean;
  /** A fixed screen chosen in the navigation: shown whatever saved view the console root is. */
  screen?: string;
  /** The id in `items/<id>` (one encoded segment), else undefined. */
  item?: string;
  /** The bind-link page (isBindLink): reserved, never a view, an item or a no-view path. */
  bindLink?: true;
  /** The id in `notify/<id>`, else undefined. */
  notify?: string;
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
  // A history entry made by choosing a fixed screen remembers it, so Back and Forward restore it.
  const saved: unknown = (history.state as { screen?: unknown } | null)?.screen;
  const screen = path === "" && typeof saved === "string" && NAV_ITEMS.some((n) => n.id === saved) ? saved : undefined;
  // `items/<id>`: one encoded segment after `items` (an escaped "/" stays in the id).
  const item = s.length === 2 && s[0] === ITEM_ROUTE && s[1] !== "" ? s[1] : undefined;
  const r: Route = { segments: s, path, bad: false };
  if (screen !== undefined) r.screen = screen;
  if (item !== undefined) r.item = item;
  if (s.length === 2 && s[0] === NOTIFY_ROUTE && s[1] !== "") r.notify = s[1];
  return r;
}
// Leaving a route: the fragment is dropped and a view's path goes back to the console's root.
// A fixed screen chosen in the navigation is kept in the entry's state.
function clearRoute(path?: string, screen?: string) {
  const root = window.location.pathname.startsWith("/console/") ? "/console/" : window.location.pathname;
  history.pushState(screen === undefined ? null : { screen }, "", (path ?? root) + window.location.search);
}
// An item destination belongs to the Overview in the navigation.
const viewOf = (r: Route) =>
  r.bad ? undefined : NAV_ITEMS.find((n) => n.id === (r.item !== undefined ? "overview" : r.notify !== undefined ? "settings" : r.segments[0]));

// A view that needs a project, opened with none in its address: the person chooses one, here or at
// the top. Either way the project picked at the top is the one the view then opens with.
function ChooseProject({ title, projects, project, onChoose, onChosen }: {
  title: string;
  projects: ItemProject[];
  project: string;
  onChoose: (id: string) => void;
  onChosen: (id: string) => void;
}) {
  useEffect(() => {
    if (project) onChosen(project);
  }, [project]);
  if (project) return null;
  return (
    <div className="flex flex-col items-start gap-2">
      <h1 className="text-xl font-semibold">{title}</h1>
      <p>Choose a project to see this.</p>
      {projects.map((p) => (
        <button key={p.project_id} onClick={() => onChoose(p.project_id)} className="rounded border px-2 py-1 text-left break-all">
          {p.project_id}
        </button>
      ))}
    </div>
  );
}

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
        // A remembered project that is no longer listed (no items, or out of scope) is dropped.
        if (project && !p.some((x) => x.project_id === project)) pick("");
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

  // A fixed screen chosen in the navigation is shown as chosen. Otherwise `/v/<view_id>` opens that
  // view, a saved view's route (`/settings`, `/`) opens that view before a fixed screen of the same
  // path, and a fixed screen's own path opens it only when no saved route takes it.
  const chosen = route.screen === undefined ? undefined : NAV_ITEMS.find((n) => n.id === route.screen);
  // `/v/<view_id>` names its view outright, so it never waits for the navigation's list.
  const canonical = route.segments[0] === "v" && route.segments.length >= 2 && route.segments[1] !== "";
  const bindLink = route.bindLink === true;
  // `notify/<id>` (a bind link from a notification) is built in: no saved view's route takes it.
  const notifyRoute = !chosen && !route.bad && !bindLink && route.notify !== undefined;
  const pending = !chosen && !route.bad && !bindLink && !viewsSettled && !canonical && !notifyRoute;
  const target = route.bad || bindLink || chosen || pending || notifyRoute ? null : viewTarget(route.segments, views);
  const fixed = chosen ?? (target || pending || bindLink ? undefined : viewOf(route));
  const noView = !pending && !bindLink && route.path !== "" && !fixed && !target;
  // `items/<id>` is the item destination a Board card links to, unless a saved view's route takes it.
  const itemId = noView || target || chosen || bindLink ? undefined : route.item;
  // The open view's route parameters by name: at its own route (`/items/<id>`) or at its canonical
  // path (`/v/<view_id>/<id>`, what a navigation entry opens), named by the view's route template.
  const targetRoute = target ? views.find((v) => v.id === target.viewId)?.spec?.route : undefined;
  const targetParams: Record<string, string> =
    target?.params ?? (target?.positional && typeof targetRoute === "string" ? paramsFromPositional(targetRoute, target.positional) : {});
  // The item open now: the item page's, or the item_id of a view opened at an item's route.
  const currentItem = itemId ?? (Object.hasOwn(targetParams, "item_id") && targetParams.item_id !== "" ? targetParams.item_id : undefined);
  // The menu lists the views the shell can always open: those that need nothing, or a project (picked
  // at the top, or chosen on the view's page: ChooseProject). A view that needs an item is not in it:
  // it is reached from the item open now, by the links above the item's page.
  const known: Record<string, string> = {
    ...(project ? { project_id: project } : {}),
    ...(currentItem ? { item_id: currentItem } : {}),
  };
  const needs = (v: ConsoleView): string[] => (typeof v.spec?.route === "string" ? routeParamNames(v.spec.route) : []);
  const menuViews = views.filter((v) => needs(v).every((n) => n === "project_id"));
  const itemViews = views.filter(
    (v) => v.id !== target?.viewId && needs(v).includes("item_id") && needs(v).every((n) => Object.hasOwn(known, n)),
  );
  // A view's canonical path with the parameters the shell knows.
  const viewPath = (v: ConsoleView, params: Record<string, string>): string =>
    ["/console/v", ...[v.id, ...needs(v).flatMap((n) => (Object.hasOwn(params, n) ? [params[n]] : []))].map(encodeURIComponent)].join("/");
  const openView = (v: ConsoleView) => {
    clearRoute(viewPath(v, known));
    setRoute(routeFromHash());
    contentRef.current?.focus();
  };
  const notifyId = notifyRoute ? route.notify : undefined;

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
          {menuViews.length > 0 && <div className="mt-2 text-xs uppercase text-slate-500 dark:text-slate-400">Views</div>}
          {menuViews.map((v) => (
            <button
              key={v.id}
              onClick={() => openView(v)}
              aria-current={target?.viewId === v.id ? "page" : undefined}
              className="rounded px-2 py-1 text-left hover:bg-slate-100 dark:hover:bg-slate-700"
            >
              {v.title || v.id}
            </button>
          ))}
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
            onChange={(e) => pick(e.target.value)}
            className="min-w-0 max-w-full rounded border border-slate-300 px-2 py-1 text-slate-900 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100"
          >
            <option value="">All projects</option>
            {projects.map((p) => (
              <option key={p.project_id} value={p.project_id}>
                {p.project_id}
              </option>
            ))}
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
          {itemViews.length > 0 && (
            <nav aria-label="This item" className="mb-3 flex flex-wrap gap-3 text-sm">
              {itemViews.map((v) => (
                <button key={v.id} onClick={() => openView(v)} className="underline">
                  {v.title || v.id}
                </button>
              ))}
            </nav>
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
            ) : bindLink ? (
              <p role="status">This link confirms a notification address. It is not opened from this console yet.</p>
            ) : noView ? null : target ? (
              // A different view (or workspace) is a new page: nothing loaded for the previous one is shown,
              // and its surface never reads with the new route's parameters.
              <ViewPage key={`${session.workspace_id} ${target.viewId}`} workspaceId={session.workspace_id} target={target} chooseProject={(v, params) => (
                <ChooseProject
                  title={v.title || v.id}
                  projects={projects}
                  project={project}
                  onChoose={(id) => {
                    pick(id);
                    contentRef.current?.focus();
                  }}
                  onChosen={(id) => {
                    // The project joins the parameters the address already gave (an item's id), in the route's order.
                    // Replaced, not pushed: Back leaves the view instead of returning to a choice already made.
                    history.replaceState(null, "", viewPath(v, { ...params, project_id: id }) + window.location.search);
                    setRoute(routeFromHash());
                  }}
                />
              )} />
            ) : notifyId !== undefined ? (
              <NotifyLink key={notifyId} session={session} notificationId={notifyId} />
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
