import { useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Board } from "../board/Board";
import { Badge } from "../components/ui/badge";
import { Home } from "../home/Home";
import { MergedPage } from "../home/MergedPage";
import { onHome } from "../home/reads";
import { AskPage } from "../inbox/AskPage";
import { useAsks } from "../inbox/asks";
import { keepOwnDrafts } from "../inbox/drafts";
import { Inbox } from "../inbox/Inbox";
import { ItemPage } from "../items/ItemPage";
import { NotifyLink } from "../settings/Notifications";
import { Me, type MeProps } from "../settings/Me";
import { SETTINGS_PAGES, settingsPages, type SettingsPageId } from "../settings/pages";
import { Settings } from "../settings/Settings";
import { Banners } from "./Banners";
import { NotFound } from "./NotFound";
import { useRead, useRefresh, useSubscriptions } from "./frame-reads";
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
  // A role the API refuses the frame's reads is not asked for them.
  const reader = canRead(session);

  // The address alone decides what is open, never how it was reached.
  const screen = route.fixed;
  const notifyId = route.notify;
  const itemId = route.item;
  const page = screen === "settings" ? (route.page ?? settingsPages(session)[0].id) : undefined;
  const notFound = !route.bindLink && !screen && itemId === undefined && notifyId === undefined;
  // What a role the frame reads nothing for may open: Home, an item, and Settings > Me. Any other
  // page is denied to it; an address that names none is unknown to it as to anyone.
  const denied = !reader && !route.bindLink && !notFound && (screen !== "overview" || route.merged !== undefined) && page !== "me" && itemId === undefined;
  // The item whose ask is open, under the Inbox.
  const askId = screen === "inbox" ? route.ask : undefined;

  // The frame reads once the address is known to be a page: an unknown one gets no frame.
  const reads = reader && !notFound;

  // What the frame shows fills in as its reads answer, and is read again on each turn.
  const tick = useRefresh(workspace, reads);
  const asks = useAsks(workspace, reads ? projects : null, () => setProjectsAttempt((n) => n + 1));
  const waiting = projectsFailed ? null : asks.count;
  const subscriptions = useSubscriptions(workspace, reads, tick);

  // For a person confined to one project, that one is always picked.
  const picked = session.project_id ?? project;
  const homeProjects = useMemo(() => projects && onHome(projects, picked), [projects, picked]);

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
    if (!notFound && !denied) rememberPage();
  }, [route, notFound, denied]);

  // Where the open page is: each step but the last leads there.
  const crumbs: { label: string; open?: () => void }[] = page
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

  if (notFound) return <NotFound onOpen={open} />;
  return (
    <div className="flex min-h-dvh flex-col bg-slate-50 text-slate-900 md:flex-row dark:bg-slate-900 dark:text-slate-100">
      {/* One navigation: the bar at the bottom of a phone, the rail at the left of a desktop. */}
      <aside className="fixed inset-x-0 bottom-0 z-10 border-t border-slate-200 bg-white pb-[env(safe-area-inset-bottom)] md:sticky md:top-0 md:flex md:h-dvh md:w-56 md:shrink-0 md:flex-col md:gap-4 md:overflow-y-auto md:border-t-0 md:border-r md:p-4 dark:border-slate-700 dark:bg-slate-800">
        <div className="hidden md:block">
          <Mark />
        </div>
        <nav aria-label="Main" className="flex gap-1 p-1 md:flex-col md:p-0">
          {entry("overview", SCREEN_LABELS.overview)}
          {/* Inbox and the Board need roles the API answers their reads for. */}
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
          {reader && entry("board", SCREEN_LABELS.board)}
          {entry("settings", SCREEN_LABELS.settings, "md:mt-2")}
        </nav>
      </aside>
      <div className="flex min-w-0 flex-1 flex-col pb-[calc(3.5rem+env(safe-area-inset-bottom))] md:pb-0">
        <Banners
          session={session}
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
          <section
            ref={contentRef}
            tabIndex={-1}
            id={screen ?? "page"}
            aria-label={notifyId !== undefined ? SCREEN_LABELS.settings : screen ? SCREEN_LABELS[screen] : itemId !== undefined ? "Item" : "Page"}
            className="outline-none"
          >
            {route.bindLink ? (
              <p role="status">This link confirms a notification address. It is not opened from this console yet.</p>
            ) : denied ? (
              <p role="alert">Your role does not open this page.</p>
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
            ) : screen === "board" ? (
              <Board
                // Another project's board is another board: nothing read for the last one is shown.
                key={`${workspace} ${project}`}
                workspaceId={workspace}
                projects={projects}
                projectsFailed={projectsFailed}
                onRetryProjects={() => setProjectsAttempt((n) => n + 1)}
                project={project}
                onOpen={open}
              />
            ) : page ? (
              <Settings {...me} page={page} onPage={(id) => openScreen("settings", id)} />
            ) : route.merged !== undefined ? (
              <MergedPage key={`${workspace} ${route.merged}`} session={session} project={route.merged} projects={homeProjects} projectsFailed={projectsFailed} onRetryProjects={() => setProjectsAttempt((n) => n + 1)} tick={tick} onOpen={open} />
            ) : (
              <Home
                session={session}
                asks={asks}
                projects={homeProjects}
                projectsFailed={projectsFailed}
                onRetryProjects={() => setProjectsAttempt((n) => n + 1)}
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
