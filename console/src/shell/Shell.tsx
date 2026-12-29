import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Badge } from "../components/ui/badge";
import { Home } from "../home/Home";
import { MergedPage } from "../home/MergedPage";
import { AskPage } from "../inbox/AskPage";
import { useAsks } from "../inbox/asks";
import { keepOwnDrafts } from "../inbox/drafts";
import { Inbox } from "../inbox/Inbox";
import { ItemPage } from "../items/ItemPage";
import { NotifyLink } from "../settings/Notifications";
import { Me, type MeProps } from "../settings/Me";
import { SETTINGS_PAGES, settingsPages, type SettingsPageId } from "../settings/pages";
import { Settings } from "../settings/Settings";
import { listViews, type ConsoleView } from "../views/api";
import { isKnownViewPath, paramsFromPositional, routeParamNames, viewTarget } from "../views/runtime";
import { ViewPage } from "../views/ViewPage";
import { Banners } from "./Banners";
import { NotFound } from "./NotFound";
import { useDrain, useRead, useRefresh, useSubscriptions } from "./frame-reads";
import { SCREEN_LABELS, isEveryAsk, routeFromHash, screenPath, writeAddress, type ScreenId } from "./routes";
import {
  PROJECT_KEY,
  THEME_KEY,
  Unauthorized,
  canRead,
  fetchProjects,
  rememberPage,
  type ItemProject,
  type Session,
} from "./session";
import { Mark } from "./Unavailable";

// Dark unless the person chose the light theme.
export function initialTheme(): "light" | "dark" {
  return localStorage.getItem(THEME_KEY) === "light" ? "light" : "dark";
}

// An entry of the one navigation: a tab of the bottom bar on a phone, a row of the rail on a desktop.
const ENTRY =
  "flex min-h-11 flex-1 items-center justify-center gap-2 rounded px-2 py-1 text-left text-sm hover:bg-slate-100 aria-[current=page]:bg-slate-100 aria-[current=page]:font-medium md:flex-none md:justify-start md:text-base dark:hover:bg-slate-700 dark:aria-[current=page]:bg-slate-700";
const CONTROL = "min-h-11 min-w-11 rounded border border-slate-300 px-3 py-1 text-left dark:border-slate-600";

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
        <button key={p.project_id} onClick={() => onChoose(p.project_id)} className="min-h-11 min-w-11 rounded border px-3 py-1 text-left break-all">
          {p.project_id}
        </button>
      ))}
    </div>
  );
}

// "run_id" as a person reads it: "Run id".
const paramLabel = (name: string) => name.charAt(0).toUpperCase() + name.slice(1).replaceAll("_", " ");

// A view that needs more than a project, opened without it (from Classic views): the person gives
// what is missing, and the page then has the view's full address.
function GiveParams({ title, missing, projects, project, onGiven }: {
  title: string;
  missing: string[];
  projects: ItemProject[];
  project: string;
  onGiven: (values: Record<string, string>) => void;
}) {
  const [typed, setTyped] = useState<Record<string, string>>({});
  // Own entries only: a parameter may be called "constructor", which every object inherits.
  const typedIn = (n: string) => (Object.hasOwn(typed, n) ? typed[n] : undefined);
  const values = Object.fromEntries(missing.map((n) => [n, (typedIn(n) ?? (n === "project_id" ? project : "")).trim()]));
  // "." and ".." are no path segments: the browser would resolve them away.
  const complete = missing.every((n) => values[n] !== "" && values[n] !== "." && values[n] !== "..");
  return (
    <form
      className="flex max-w-md flex-col items-start gap-3"
      onSubmit={(e) => {
        e.preventDefault();
        if (complete) onGiven(values);
      }}
    >
      <h1 className="text-xl font-semibold">{title}</h1>
      <p>Say what to show.</p>
      {missing.map((n) => (
        <label key={n} className="flex w-full flex-col gap-1">
          {n === "project_id" ? "Project" : paramLabel(n)}
          {n === "project_id" ? (
            <select value={values[n]} onChange={(e) => setTyped({ ...typed, [n]: e.target.value })} className={`${CONTROL} dark:bg-slate-800`}>
              <option value="">Choose a project</option>
              {projects.map((p) => (
                <option key={p.project_id} value={p.project_id}>
                  {p.project_id}
                </option>
              ))}
            </select>
          ) : (
            <input value={typedIn(n) ?? ""} onChange={(e) => setTyped({ ...typed, [n]: e.target.value })} className={`${CONTROL} dark:bg-slate-800`} />
          )}
        </label>
      ))}
      <button type="submit" disabled={!complete} className={`${CONTROL} disabled:opacity-50`}>
        Open
      </button>
    </form>
  );
}

function MeMenu(props: MeProps) {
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
        <Me {...props} />
      </div>
    </details>
  );
}

export function Shell({
  session,
  onSignOut,
}: {
  session: Session;
  onSignOut: () => void;
}) {
  const workspace = session.workspace_id;
  // What somebody else typed in this browser and never sent is gone, whatever page opens.
  useState(() => keepOwnDrafts(session));
  const [theme, setTheme] = useState(initialTheme);
  // Null until listItemProjects answers.
  const [projects, setProjects] = useState<ItemProject[] | null>(null);
  const [projectsFailed, setProjectsFailed] = useState(false);
  const contentRef = useRef<HTMLElement>(null);
  // Set by opening a page here: its content takes the focus once it is shown.
  const focusNext = useRef(false);
  const [route, setRoute] = useState(routeFromHash);
  const [project, setProject] = useState(sessionStorage.getItem(PROJECT_KEY) ?? "");
  // Null until listViews answers: until then (or its failure) a path cannot be told apart from a
  // saved route, so none is opened.
  const [listed, setListed] = useState<ConsoleView[] | null>(null);
  const [viewsFailed, setViewsFailed] = useState(false);
  // A role the API refuses the views is not asked for them: it has none.
  const reader = canRead(session);
  const views = listed ?? [];
  const viewsSettled = listed !== null || viewsFailed || !reader;

  // A fixed screen's own address, an item's, and one that can name nothing, are settled without the views.
  // Otherwise `/v/<view_id>` opens that view, and a saved view's route (`/settings`) opens that
  // view before a fixed screen of the same path. The address alone decides, never how it was reached.
  const reserved = route.bad || route.bindLink === true || route.own === true || route.item !== undefined;
  // `notify/<id>` (a bind link from a notification) is built in: no saved view's route takes it.
  const notifyId = reserved ? undefined : route.notify;
  // `/v/<view_id>` names its view outright, so it never waits for the navigation's list.
  const canonical = route.segments[0] === "v" && route.segments.length >= 2 && route.segments[1] !== "";
  const pending = !reserved && notifyId === undefined && !viewsSettled && !canonical;
  const target = reserved || notifyId !== undefined || pending || !reader ? null : viewTarget(route.segments, views);
  const screen = target || pending ? undefined : route.fixed;
  // `items/<id>` is the item's own screen, whatever a saved view's route is: the built-in Item view
  // (`/items/{item_id}`) is still reached from it, at `/v/item/<id>`.
  const itemId = route.item;
  const page = screen === "settings" ? (route.page ?? settingsPages(session)[0].id) : undefined;
  const unknown = !route.bindLink && !pending && !target && !screen && itemId === undefined && notifyId === undefined;
  // What a role the frame reads nothing for may open: Home, an item, and Settings > Me. Any other
  // page is denied to it, a shipped view's own route included; an address that names none is unknown
  // to it as to anyone.
  const denied = !reader && !route.bad && !route.bindLink && (screen !== "overview" || route.merged !== undefined) && page !== "me" && itemId === undefined && (!unknown || isKnownViewPath(route.segments));
  // Without the list of views, an address may be one of theirs: that is what is said, not that it is no page.
  const unlisted = unknown && !route.bad && reader && listed === null;
  const notFound = unknown && !unlisted && !denied;
  // The item whose ask is open, under the Inbox.
  const askId = screen === "inbox" ? route.ask : undefined;

  // The frame reads once the address is known to be a page: an unknown one gets no frame.
  const maybeUnknown = pending && route.fixed === undefined;
  const reads = reader && !notFound && !maybeUnknown;

  // What the frame shows fills in as its reads answer, and is read again on each turn.
  const tick = useRefresh(workspace, reads);
  const asks = useAsks(workspace, reads ? projects : null, () => setProjectsAttempt((n) => n + 1));
  const waiting = projectsFailed ? null : asks.count;
  const drain = useDrain(workspace, reads, tick);
  const subscriptions = useSubscriptions(workspace, reads, tick);

  // The classic views are the workspace's (listViews), read once; a failed read is tried again.
  useRead(reader && listed === null && !route.bad ? () => listViews(workspace) : null, workspace, tick, (r) => {
    if (r && "value" in r) setListed(Array.isArray(r.value) ? r.value : []);
    else if (r && !(r.error instanceof Unauthorized)) setViewsFailed(true);
  });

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
  useRead(reads ? () => fetchProjects(workspace) : null, workspace, `${tick} ${projectsAttempt}`, (r) => {
    if (r && "value" in r) {
      setProjects(r.value);
      setProjectsFailed(false);
      // A remembered project that is no longer listed (no items, or out of scope) is dropped.
      const remembered = sessionStorage.getItem(PROJECT_KEY);
      if (remembered && !r.value.some((x) => x.project_id === remembered)) pick("");
    } else if (r && !(r.error instanceof Unauthorized)) {
      // A 401 for the current token already signed out (apiGet); a stale one changes nothing.
      setProjectsFailed(true);
    }
  });

  function pick(id: string) {
    setProject(id);
    if (id) sessionStorage.setItem(PROJECT_KEY, id);
    else sessionStorage.removeItem(PROJECT_KEY);
    // The address no longer says every project once one is picked, so a reload keeps the pick.
    if (id && isEveryAsk()) {
      const url = new URL(window.location.href);
      url.searchParams.delete("project");
      history.replaceState(history.state, "", url.pathname + url.search + url.hash);
    }
  }
  // Before the page is painted, so no project's asks alone are shown first.
  useLayoutEffect(() => {
    if (isEveryAsk()) pick("");
  }, [route]);
  function open(path: string) {
    writeAddress(path);
    focusNext.current = true;
    setRoute(routeFromHash());
  }
  const openScreen = (id: ScreenId, page?: SettingsPageId) => open(screenPath(id, page));
  useEffect(() => {
    if (focusNext.current) contentRef.current?.focus();
    focusNext.current = false;
  }, [route]);

  useEffect(() => {
    if (!unknown && !pending && !denied) rememberPage();
  }, [route, unknown, pending, denied]);

  const titleOf = (id: string) => views.find((v) => v.id === id)?.title || id;
  // The open view's route parameters by name: at its own route (`/items/<id>`) or at its canonical
  // path (`/v/<view_id>/<id>`, what a navigation entry opens), named by the view's route template.
  const targetRoute = target ? views.find((v) => v.id === target.viewId)?.spec?.route : undefined;
  const targetParams: Record<string, string> =
    target?.params ?? (target?.positional && typeof targetRoute === "string" ? paramsFromPositional(targetRoute, target.positional) : {});
  // The item open now: the item page's, or the item_id of a view opened at an item's route.
  const currentItem = itemId ?? (Object.hasOwn(targetParams, "item_id") && targetParams.item_id !== "" ? targetParams.item_id : undefined);
  const known: Record<string, string> = {
    ...(project ? { project_id: project } : {}),
    ...(currentItem ? { item_id: currentItem } : {}),
  };
  const needs = (v: ConsoleView): string[] => (typeof v.spec?.route === "string" ? routeParamNames(v.spec.route) : []);
  // Every view is reached from the frame: one of an item (and at most its project) by the links above
  // that item's page, any other by its entry in Classic views. What an entry's view still needs is
  // asked for on the view's page (ChooseProject, GiveParams).
  const ofItem = (v: ConsoleView) => needs(v)[0] === "item_id" && needs(v).every((n) => n === "item_id" || n === "project_id");
  const menuViews = views.filter((v) => !ofItem(v));
  const itemViews = views.filter(
    (v) =>
      currentItem !== undefined &&
      v.id !== target?.viewId &&
      (ofItem(v) || (needs(v).includes("item_id") && needs(v).every((n) => Object.hasOwn(known, n)))),
  );
  // A view's canonical path with the parameters given. They are positional, so it ends at the first missing one.
  const viewPath = (v: ConsoleView, params: Record<string, string>): string => {
    const names = needs(v);
    const missing = names.findIndex((n) => !Object.hasOwn(params, n));
    return ["/console/v", ...[v.id, ...(missing < 0 ? names : names.slice(0, missing)).map((n) => params[n])].map(encodeURIComponent)].join("/");
  };

  // Where the open page is: each step but the last leads there.
  const crumbs: { label: string; open?: () => void }[] = target
    ? [{ label: SCREEN_LABELS.views, open: () => openScreen("views") }, { label: titleOf(target.viewId) }]
    : page
      ? [{ label: SCREEN_LABELS.settings, open: () => openScreen("settings") }, { label: SETTINGS_PAGES.find((p) => p.id === page)?.label ?? page }]
      : askId !== undefined
        ? [{ label: SCREEN_LABELS.inbox, open: () => openScreen("inbox") }, { label: "Ask" }]
        : screen === "overview" && route.merged !== undefined
          ? [{ label: SCREEN_LABELS.overview, open: () => openScreen("overview") }, { label: "Merged" }]
        : screen
          ? [{ label: SCREEN_LABELS[screen] }]
          : itemId !== undefined
            ? [{ label: SCREEN_LABELS.overview, open: () => openScreen("overview") }, { label: "Item" }]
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

  const me: MeProps = { session, theme, onTheme: () => setTheme(theme === "dark" ? "light" : "dark"), onSignOut };

  if (notFound) return <NotFound onOpen={open} viewsUnread={!reader && !route.bad} />;
  return (
    <div className="flex min-h-dvh flex-col bg-slate-50 text-slate-900 md:flex-row dark:bg-slate-900 dark:text-slate-100">
      {/* One navigation: the bar at the bottom of a phone, the rail at the left of a desktop. */}
      <aside className="fixed inset-x-0 bottom-0 z-10 border-t border-slate-200 bg-white pb-[env(safe-area-inset-bottom)] md:sticky md:top-0 md:flex md:h-dvh md:w-56 md:shrink-0 md:flex-col md:gap-4 md:overflow-y-auto md:border-t-0 md:border-r md:p-4 dark:border-slate-700 dark:bg-slate-800">
        <div className="hidden md:block">
          <Mark />
        </div>
        <nav aria-label="Main" className="flex gap-1 p-1 md:flex-col md:p-0">
          {entry("overview", SCREEN_LABELS.overview)}
          {/* Inbox and the views need roles the API answers their reads for. */}
          {reader && entry(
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
          {reader && (
            <button onClick={() => openScreen("views")} aria-current={screen === "views" || target ? "page" : undefined} className={`${ENTRY} md:hidden`}>
              Views
            </button>
          )}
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
          subscriptions={subscriptions.failed === null ? subscriptions.value : null}
          onSubscriptions={settingsPages(session).some((p) => p.id === "subscriptions") ? () => openScreen("settings", "subscriptions") : undefined}
        />
        <header className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1 border-b border-slate-200 bg-white px-3 py-2 md:px-6 dark:border-slate-700 dark:bg-slate-800">
          <ol aria-label="Breadcrumbs" className="order-1 flex min-w-0 flex-1 items-center gap-2 text-sm">
            {crumbs.map((c, i) => (
              <li key={i} className={i < crumbs.length - 1 ? "shrink-0" : "min-w-0 truncate"} aria-current={i === crumbs.length - 1 ? "page" : undefined}>
                {i < crumbs.length - 1 ? (
                  <button onClick={c.open} aria-label={`Back to ${c.label}`} className="min-h-11 min-w-11 underline">
                    {c.label}
                  </button>
                ) : (
                  <>{i > 0 && "/ "}{c.label}</>
                )}
              </li>
            ))}
          </ol>
          {reader && (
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
          )}
          <div className="order-2 md:order-3">
            <MeMenu {...me} />
          </div>
        </header>
        <main className="min-w-0 flex-1 p-3 md:p-6">
          {itemViews.length > 0 && (
            <nav aria-label="This item" className="mb-3 flex flex-wrap items-center gap-3 text-sm">
              {itemId !== undefined && <span className="text-slate-500 dark:text-slate-400">Classic views</span>}
              {itemViews.map((v) => (
                <button key={v.id} onClick={() => open(viewPath(v, known))} className="min-h-11 min-w-11 underline">
                  {v.title || v.id}
                </button>
              ))}
            </nav>
          )}
          <section
            ref={contentRef}
            tabIndex={-1}
            id={target ? `view-${target.viewId}` : (screen ?? "page")}
            aria-label={target ? titleOf(target.viewId) : notifyId !== undefined ? SCREEN_LABELS.settings : screen ? SCREEN_LABELS[screen] : itemId !== undefined ? "Item" : "Page"}
            className="outline-none"
          >
            {pending ? (
              <p role="status">Loading…</p>
            ) : route.bindLink ? (
              <p role="status">This link confirms a notification address. It is not opened from this console yet.</p>
            ) : denied ? (
              <p role="alert">Your role does not open this page.</p>
            ) : unlisted ? (
              <p role="alert">Sortyard is not answering: its views could not be listed. This page opens when they are.</p>
            ) : target ? (
              // A different view (or workspace) is a new page: nothing loaded for the previous one is shown,
              // and its surface never reads with the new route's parameters.
              <ViewPage key={`${workspace} ${target.viewId}`} workspaceId={workspace} target={target} askParams={(v, params, missing) => {
                // What the person gives joins the parameters the address already gave (an item's id), in the route's order.
                // Replaced, not pushed: Back leaves the view instead of returning to a choice already made.
                const give = (values: Record<string, string>) => {
                  history.replaceState(null, "", viewPath(v, { ...params, ...values }) + window.location.search);
                  setRoute(routeFromHash());
                };
                const asked = { title: v.title || v.id, projects: projects ?? [], project };
                return missing.length === 1 && missing[0] === "project_id" ? (
                  <ChooseProject
                    {...asked}
                    onChoose={(id) => {
                      pick(id);
                      contentRef.current?.focus();
                    }}
                    onChosen={(id) => give({ project_id: id })}
                  />
                ) : (
                  <GiveParams {...asked} missing={missing} onGiven={give} />
                );
              }} />
            ) : notifyId !== undefined ? (
              <NotifyLink key={notifyId} session={session} notificationId={notifyId} />
            ) : itemId !== undefined ? (
              <ItemPage key={`${workspace} ${itemId}`} session={session} itemId={itemId} tab={route.tab ?? "timeline"} tick={tick} onOpen={open} />
            ) : askId !== undefined ? (
              <AskPage key={askId} session={session} itemId={askId} asks={asks} tick={tick} onOpen={open} />
            ) : screen === "inbox" ? (
              <Inbox
                session={session}
                asks={asks}
                projects={projects}
                projectsFailed={projectsFailed}
                onRetryProjects={() => setProjectsAttempt((n) => n + 1)}
                project={project}
                onProject={pick}
                onOpen={open}
              />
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
              <Settings {...me} page={page} onPage={(id) => openScreen("settings", id)} />
            ) : route.merged !== undefined ? (
              <MergedPage key={`${workspace} ${route.merged}`} session={session} project={route.merged} tick={tick} onOpen={open} />
            ) : (
              <Home
                session={session}
                asks={asks}
                projects={projects}
                projectsFailed={projectsFailed}
                onRetryProjects={() => setProjectsAttempt((n) => n + 1)}
                subscriptions={subscriptions}
                onOpen={open}
              />
            )}
          </section>
        </main>
      </div>
    </div>
  );
}

export { routeFromHash };
