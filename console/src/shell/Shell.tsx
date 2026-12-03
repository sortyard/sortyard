import { useEffect, useRef, useState, type ReactNode } from "react";
import { Badge } from "../components/ui/badge";
import { InertText } from "../catalog/text";
import { Settings } from "../settings/Settings";
import { NAV_ITEMS } from "./nav-items";
import {
  PROJECT_KEY,
  THEME_KEY,
  Unauthorized,
  fetchProjects,
  type ItemProject,
  type Session,
} from "./session";

function initialTheme(): "light" | "dark" {
  return localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light";
}

// An internal Link renders as `#/<view>/...` (text.tsx routeHref); the first segment names a nav view.
// A malformed percent escape is shown as typed and has no view: `bad` keeps the failure, so a
// recognised prefix (`#/overview/%`) does not open a view. `#/items/<id>` (the schema's `/items/{id}`,
// what a Board card links to) is the item destination; `#/overview/...` stays the Overview, so a
// Table row link there keeps showing the Overview.
const ITEM_ROUTE = "items";
interface Route {
  segments: string[];
  path: string;
  bad: boolean;
  /** The id in `items/<id>` (one encoded segment), else undefined. */
  item?: string;
}
// The encoded path is split first, then each segment decoded, so an escaped "/" stays inside its segment.
export function routeFromHash(): Route {
  const raw = window.location.hash.replace(/^#/, "").replace(/^\/+/, "");
  try {
    const segments = raw.split("/").map(decodeURIComponent);
    const item = segments.length === 2 && segments[0] === ITEM_ROUTE && segments[1] !== "" ? segments[1] : undefined;
    return { segments, path: segments.join("/"), bad: false, item };
  } catch {
    return { segments: raw.split("/"), path: raw, bad: true };
  }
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

  // Following an internal link: a route whose first segment is a view opens it; any other route
  // is reported below, not silently ignored.
  useEffect(() => {
    const onHash = () => {
      const r = routeFromHash();
      setRoute(r);
      const view = viewOf(r);
      if (view) setActive(view.id);
    };
    window.addEventListener("hashchange", onHash);
    onHash();
    return () => window.removeEventListener("hashchange", onHash);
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

  const noView = route.path !== "" && !viewOf(route);
  const itemId = noView ? undefined : route.item;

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
                // Choosing a view leaves a stale fragment (and its no-view state) behind.
                setRoute({ segments: [""], path: "", bad: false });
                if (window.location.hash) history.replaceState(null, "", window.location.pathname + window.location.search);
                contentRef.current?.focus();
              }}
              aria-current={active === n.id && !noView ? "page" : undefined}
              className="rounded px-2 py-1 text-left hover:bg-slate-100 dark:hover:bg-slate-700"
            >
              {n.label}
            </button>
          ))}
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
          <section
            ref={contentRef}
            tabIndex={-1}
            id={active} aria-label={NAV_ITEMS.find((n) => n.id === active)?.label}
            className="outline-none"
          >
            {noView ? null : active === "settings" ? (
              <Settings session={session} />
            ) : itemId !== undefined ? (
              <div className="flex flex-col gap-2">
                <h1 className="text-xl font-semibold">
                  Item <span className="break-all"><InertText value={itemId} /></span>
                </h1>
                <a href="#/overview" className="text-sm underline">
                  Back to Overview
                </a>
              </div>
            ) : (
              children
            )}
          </section>
        </main>
      </div>
    </div>
  );
}
