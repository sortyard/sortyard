import { useEffect, useRef, useState, type ReactNode } from "react";
import { Badge } from "../components/ui/badge";
import { InertText } from "../catalog/text";
import { NotifyLink } from "../settings/Notifications";
import { SETTINGS_PAGES, settingsPages, type SettingsPageId } from "../settings/pages";
import { Settings } from "../settings/Settings";
import { listViews, type ConsoleView } from "../views/api";
import { paramsFromPositional, routeParamNames, viewTarget, type ViewTarget } from "../views/runtime";
import { ViewPage } from "../views/ViewPage";
import { Banners } from "./Banners";
import { useAskCount, useDrain, useRefresh, useSubscriptions } from "./frame-reads";
import { SCREEN_LABELS, routeFromHash, screenPath, writeAddress, type ScreenId } from "./routes";
import {
  PROJECT_KEY,
  THEME_KEY,
  Unauthorized,
  fetchProjects,
  lastPage,
  rememberPage,
  type ItemProject,
  type Session,
} from "./session";
import { Mark } from "./Unavailable";

// Dark unless the person chose the light theme.
export function initialTheme(): "light" | "dark" {
  return localStorage.getItem(THEME_KEY) === "light" ? "light" : "dark";
}

// Until its own screen ships, the Inbox is this built-in view.
const INBOX_VIEW: ViewTarget = { viewId: "decisions", positional: [] };

// An entry of the one navigation: a tab of the bottom bar on a phone, a row of the rail on a desktop.
const ENTRY =
  "flex min-h-11 flex-1 items-center justify-center gap-2 rounded px-2 py-1 text-left text-sm hover:bg-slate-100 aria-[current=page]:bg-slate-100 aria-[current=page]:font-medium md:flex-none md:justify-start md:text-base dark:hover:bg-slate-700 dark:aria-[current=page]:bg-slate-700";
const CONTROL = "min-h-11 rounded border border-slate-300 px-3 py-1 text-left dark:border-slate-600";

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
        <button key={p.project_id} onClick={() => onChoose(p.project_id)} className="min-h-11 rounded border px-3 py-1 text-left break-all">
          {p.project_id}
        </button>
      ))}
    </div>
  );
}

// Who is signed in, and what is theirs alone: the theme and signing out.
function MeMenu({ session, theme, onTheme, onSignOut }: { session: Session; theme: "light" | "dark"; onTheme: () => void; onSignOut: () => void }) {
  const ref = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const close = (e: Event) => {
      const menu = ref.current;
      if (!menu?.open) return;
      if (e instanceof KeyboardEvent ? e.key === "Escape" : !menu.contains(e.target as Node)) menu.open = false;
    };
    document.addEventListener("pointerdown", close);
    document.addEventListener("keydown", close);
    return () => {
      document.removeEventListener("pointerdown", close);
      document.removeEventListener("keydown", close);
    };
  }, []);
  return (
    <details ref={ref} className="relative">
      <summary className={`flex cursor-pointer list-none items-center ${CONTROL}`}>Me</summary>
      <div className="absolute right-0 z-20 mt-1 flex w-64 flex-col gap-2 rounded border border-slate-200 bg-white p-3 text-sm shadow-lg dark:border-slate-700 dark:bg-slate-800">
        <div>
          Role: <Badge>{session.role}</Badge>
        </div>
        <div>
          Workspace: <span data-testid="workspace" className="break-all">{session.workspace_id}</span>
        </div>
        <button onClick={onTheme} className={CONTROL}>
          {theme === "dark" ? "Light theme" : "Dark theme"}
        </button>
        <button onClick={onSignOut} className={CONTROL}>
          Sign out
        </button>
      </div>
    </details>
  );
}

// An address that names nothing: Home, and the last page this tab showed.
function NotFound({ onOpen }: { onOpen: (path: string) => void }) {
  const last = lastPage();
  const link = (path: string, label: string) => (
    <a
      href={path}
      onClick={(e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey) return;
        e.preventDefault();
        onOpen(path);
      }}
      className="inline-flex min-h-11 items-center underline"
    >
      {label}
    </a>
  );
  return (
    <div role="status" className="flex flex-col items-start gap-2">
      <h1 className="text-xl font-semibold">There is no page at this address.</h1>
      {link("/console/", "Go to Home")}
      {last !== null && last !== "/console/" && link(last, "Go to the last page you visited")}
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
  const workspace = session.workspace_id;
  const [theme, setTheme] = useState(initialTheme);
  // Null until listItemProjects answers.
  const [projects, setProjects] = useState<ItemProject[] | null>(null);
  const [projectsFailed, setProjectsFailed] = useState(false);
  const contentRef = useRef<HTMLElement>(null);
  const [route, setRoute] = useState(routeFromHash);
  const [project, setProject] = useState(sessionStorage.getItem(PROJECT_KEY) ?? "");
  // Null until listViews answers: until then (or its failure) a path cannot be told apart from a
  // saved route, so none is opened.
  const [listed, setListed] = useState<ConsoleView[] | null>(null);
  const [viewsFailed, setViewsFailed] = useState(false);
  const views = listed ?? [];
  const viewsSettled = listed !== null || viewsFailed;

  // What the frame shows fills in as its reads answer, and is read again on each turn.
  const tick = useRefresh(workspace);
  const waiting = useAskCount(workspace, projectsFailed ? null : projects);
  const drain = useDrain(workspace, tick);
  const subscriptions = useSubscriptions(workspace, tick);

  // The classic views are the workspace's (listViews), read once; a failed read is tried again.
  const viewsTurn = listed === null ? tick : 0;
  useEffect(() => {
    if (listed !== null) return;
    let live = true;
    listViews(workspace).then(
      (v) => {
        if (live) setListed(Array.isArray(v) ? v : []);
      },
      (e) => {
        if (live && !(e instanceof Unauthorized)) setViewsFailed(true);
      },
    );
    return () => {
      live = false;
    };
  }, [workspace, viewsTurn]);

  // Following an internal link, Back and Forward: the address names the screen.
  useEffect(() => {
    const onAddress = () => setRoute(routeFromHash());
    window.addEventListener("hashchange", onAddress);
    window.addEventListener("popstate", onAddress);
    onAddress();
    return () => {
      window.removeEventListener("hashchange", onAddress);
      window.removeEventListener("popstate", onAddress);
    };
  }, []);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", theme === "dark");
    localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  const [projectsAttempt, setProjectsAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    fetchProjects(workspace).then(
      (p) => {
        if (!live) return;
        setProjects(p);
        setProjectsFailed(false);
        // A remembered project that is no longer listed (no items, or out of scope) is dropped.
        const remembered = sessionStorage.getItem(PROJECT_KEY);
        if (remembered && !p.some((x) => x.project_id === remembered)) pick("");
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
  }, [workspace, projectsAttempt, tick]);

  function pick(id: string) {
    setProject(id);
    if (id) sessionStorage.setItem(PROJECT_KEY, id);
    else sessionStorage.removeItem(PROJECT_KEY);
  }
  function open(path: string, screen?: ScreenId) {
    writeAddress(path, screen);
    setRoute(routeFromHash());
    contentRef.current?.focus();
  }
  const openScreen = (id: ScreenId, page?: SettingsPageId) => open(screenPath(id, page), id);

  // A fixed screen chosen in the frame is shown as chosen. Otherwise `/v/<view_id>` opens that
  // view, a saved view's route (`/settings`, `/`) opens that view before a fixed screen of the same
  // path, and a fixed screen's own path opens it only when no saved route takes it.
  const reserved = route.bad || route.bindLink === true || route.chosen === true;
  // `notify/<id>` (a bind link from a notification) is built in: no saved view's route takes it.
  const notifyId = reserved ? undefined : route.notify;
  // `/v/<view_id>` names its view outright, so it never waits for the navigation's list.
  const canonical = route.segments[0] === "v" && route.segments.length >= 2 && route.segments[1] !== "";
  const pending = !reserved && notifyId === undefined && !viewsSettled && !canonical;
  const target = reserved || notifyId !== undefined || pending ? null : viewTarget(route.segments, views);
  const screen = target || pending ? undefined : route.fixed;
  // `items/<id>` is the item destination a Board card links to, unless a saved view's route takes it.
  const itemId = reserved || target || pending ? undefined : route.item;
  const unknown = !route.bindLink && !pending && !target && !screen && itemId === undefined && notifyId === undefined;
  // Without the list of views, an address may be one of theirs: that is what is said, not that it is no page.
  const unlisted = unknown && !route.bad && listed === null;
  const notFound = unknown && !unlisted;
  const page = screen === "settings" ? (route.page ?? settingsPages(session)[0].id) : undefined;
  const shown = screen === "inbox" ? INBOX_VIEW : target;

  useEffect(() => {
    if (!unknown && !pending) rememberPage();
  }, [route, unknown, pending]);

  const titleOf = (id: string) => views.find((v) => v.id === id)?.title || id;
  // The open view's route parameters by name: at its own route (`/items/<id>`) or at its canonical
  // path (`/v/<view_id>/<id>`, what a navigation entry opens), named by the view's route template.
  const targetRoute = target ? views.find((v) => v.id === target.viewId)?.spec?.route : undefined;
  const targetParams: Record<string, string> =
    target?.params ?? (target?.positional && typeof targetRoute === "string" ? paramsFromPositional(targetRoute, target.positional) : {});
  // The item open now: the item page's, or the item_id of a view opened at an item's route.
  const currentItem = itemId ?? (Object.hasOwn(targetParams, "item_id") && targetParams.item_id !== "" ? targetParams.item_id : undefined);
  // The classic views listed are those the shell can always open: those that need nothing, or a project
  // (picked at the top, or chosen on the view's page: ChooseProject). A view that needs an item is not
  // among them: it is reached from the item open now, by the links above the item's page.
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

  // Where the open page is: each step but the last leads there.
  const crumbs: { label: string; open?: () => void }[] = target
    ? [{ label: SCREEN_LABELS.views, open: () => openScreen("views") }, { label: titleOf(target.viewId) }]
    : page
      ? [{ label: SCREEN_LABELS.settings, open: () => openScreen("settings") }, { label: SETTINGS_PAGES.find((p) => p.id === page)?.label ?? page }]
      : screen
        ? [{ label: SCREEN_LABELS[screen] }]
        : itemId !== undefined
          ? [{ label: "Item" }]
          : [];

  const viewButtons = menuViews.map((v) => (
    <button key={v.id} onClick={() => open(viewPath(v, known))} aria-current={target?.viewId === v.id ? "page" : undefined} className={ENTRY}>
      {v.title || v.id}
    </button>
  ));
  const viewsNote = listed === null && viewsFailed ? "Views could not be listed." : null;
  const entry = (id: ScreenId, label: ReactNode, className = "") => (
    <button
      onClick={() => openScreen(id)}
      aria-current={screen === id || (id === "overview" && itemId !== undefined) || (id === "settings" && notifyId !== undefined) ? "page" : undefined}
      className={`${ENTRY} ${className}`}
    >
      {label}
    </button>
  );

  return (
    <div className="flex min-h-dvh flex-col bg-slate-50 text-slate-900 md:flex-row dark:bg-slate-900 dark:text-slate-100">
      {/* One navigation: the bar at the bottom of a phone, the rail at the left of a desktop. */}
      <aside className="fixed inset-x-0 bottom-0 z-10 border-t border-slate-200 bg-white pb-[env(safe-area-inset-bottom)] md:sticky md:top-0 md:flex md:h-dvh md:w-56 md:shrink-0 md:flex-col md:gap-4 md:overflow-y-auto md:border-t-0 md:border-r md:p-4 dark:border-slate-700 dark:bg-slate-800">
        <div className="hidden md:block">
          <Mark />
        </div>
        <nav aria-label="Main" className="flex gap-1 p-1 md:flex-col md:p-0">
          {entry("overview", SCREEN_LABELS.overview)}
          {entry(
            "inbox",
            <>
              {SCREEN_LABELS.inbox}{" "}
              {waiting !== null && (
                <Badge aria-label={`${waiting} waiting`} className={waiting > 0 ? "border-transparent bg-amber-300 text-slate-900 dark:bg-amber-300 dark:text-slate-900" : undefined}>
                  {waiting}
                </Badge>
              )}
            </>,
          )}
          {/* A phone's bar has no room for the list: its entry opens the page that has it. */}
          <button onClick={() => openScreen("views")} aria-current={screen === "views" || target ? "page" : undefined} className={`${ENTRY} md:hidden`}>
            Views
          </button>
          {(menuViews.length > 0 || viewsNote) && (
            <div className="hidden flex-col gap-1 md:flex">
              <div className="mt-2 text-xs text-slate-500 uppercase dark:text-slate-400">{SCREEN_LABELS.views}</div>
              {viewButtons}
              {viewsNote && <span className="text-xs text-slate-500 dark:text-slate-400">{viewsNote}</span>}
            </div>
          )}
          {entry("settings", SCREEN_LABELS.settings, "md:mt-2")}
        </nav>
      </aside>
      <div className="flex min-w-0 flex-1 flex-col pb-[calc(3.5rem+env(safe-area-inset-bottom))] md:pb-0">
        <Banners
          session={session}
          drain={drain}
          subscriptions={subscriptions}
          onSubscriptions={settingsPages(session).some((p) => p.id === "subscriptions") ? () => openScreen("settings", "subscriptions") : undefined}
        />
        <header className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 border-b border-slate-200 bg-white px-3 py-2 md:px-6 dark:border-slate-700 dark:bg-slate-800">
          <ol aria-label="Breadcrumbs" className="order-1 flex min-w-0 flex-1 items-center gap-2 text-sm">
            {crumbs.map((c, i) => (
              <li key={i} className={i < crumbs.length - 1 ? "shrink-0" : "min-w-0 truncate"} aria-current={i === crumbs.length - 1 ? "page" : undefined}>
                {i < crumbs.length - 1 ? (
                  <button onClick={c.open} aria-label={`Back to ${c.label}`} className="min-h-11 underline">
                    {c.label}
                  </button>
                ) : (
                  <>{i > 0 && "/ "}{c.label}</>
                )}
              </li>
            ))}
          </ol>
          <div className="order-3 flex w-full min-w-0 flex-wrap items-center gap-2 md:order-2 md:w-auto">
            <label htmlFor="project-picker">Project</label>
            <select
              id="project-picker"
              value={project}
              onChange={(e) => pick(e.target.value)}
              className="min-h-11 min-w-0 flex-1 rounded border border-slate-300 px-2 py-1 text-slate-900 md:max-w-64 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100"
            >
              <option value="">All projects</option>
              {(projects ?? []).map((p) => (
                <option key={p.project_id} value={p.project_id}>
                  {p.project_id}
                </option>
              ))}
            </select>
            {/* A list already shown stays when a later read of it fails: that one is tried again quietly. */}
            {projectsFailed && projects === null && (
              <>
                <span role="alert" className="text-sm text-red-600 dark:text-red-400">
                  Sortyard is not answering.
                </span>
                <button onClick={() => setProjectsAttempt((n) => n + 1)} className={CONTROL}>
                  Retry
                </button>
              </>
            )}
          </div>
          <div className="order-2 md:order-3">
            <MeMenu session={session} theme={theme} onTheme={() => setTheme(theme === "dark" ? "light" : "dark")} onSignOut={onSignOut} />
          </div>
        </header>
        <main className="min-w-0 flex-1 p-3 md:p-6">
          {itemViews.length > 0 && (
            <nav aria-label="This item" className="mb-3 flex flex-wrap gap-3 text-sm">
              {itemViews.map((v) => (
                <button key={v.id} onClick={() => open(viewPath(v, known))} className="min-h-11 underline">
                  {v.title || v.id}
                </button>
              ))}
            </nav>
          )}
          <section
            ref={contentRef}
            tabIndex={-1}
            id={target ? `view-${target.viewId}` : (screen ?? "page")}
            aria-label={target ? titleOf(target.viewId) : notifyId !== undefined ? SCREEN_LABELS.settings : screen ? SCREEN_LABELS[screen] : "Page"}
            className="outline-none"
          >
            {pending ? (
              <p role="status">Loading…</p>
            ) : route.bindLink ? (
              <p role="status">This link confirms a notification address. It is not opened from this console yet.</p>
            ) : notFound ? (
              <NotFound onOpen={open} />
            ) : unlisted ? (
              <p role="alert">Sortyard is not answering: its views could not be listed. This page opens when they are.</p>
            ) : shown ? (
              // A different view (or workspace) is a new page: nothing loaded for the previous one is shown,
              // and its surface never reads with the new route's parameters.
              <ViewPage key={`${workspace} ${shown.viewId}`} workspaceId={workspace} target={shown} chooseProject={(v, params) => (
                <ChooseProject
                  title={v.title || v.id}
                  projects={projects ?? []}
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
                <a href="#/overview" className="inline-flex min-h-11 items-center text-sm underline">
                  Back to Home
                </a>
              </div>
            ) : screen === "views" ? (
              <div className="flex max-w-md flex-col gap-1">
                <h1 className="mb-2 text-xl font-semibold">{SCREEN_LABELS.views}</h1>
                {viewButtons}
                {listed === null ? (
                  <p role="status">{viewsNote ?? "Loading…"}</p>
                ) : (
                  menuViews.length === 0 && <p>There are no views.</p>
                )}
              </div>
            ) : page ? (
              <Settings session={session} page={page} onPage={(id) => openScreen("settings", id)} />
            ) : (
              children
            )}
          </section>
        </main>
      </div>
    </div>
  );
}

export { routeFromHash };
