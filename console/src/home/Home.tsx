// Home (`/console/`): what waits for the person, what runs, the subscriptions that need a look, and
// what was merged this week. Each card reads on its own, so one that fails leaves the others.
import type { ReactNode } from "react";
import { InertText } from "../catalog/text";
import { Alert } from "../components/ui/alert";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Loading } from "../components/ui/loading";
import { Time } from "../components/ui/time";
import { askCause, isYours, type Asks } from "../inbox/asks";
import { ranked, useNow } from "../inbox/Inbox";
import type { Subscription } from "../settings/subscriptions-api";
import { useKeptRead, type Kept } from "../shell/frame-reads";
import { PageLink } from "../shell/NotFound";
import { askPath, itemPath, mergedPath, screenPath } from "../shell/routes";
import { canRead, type ItemProject, type Session } from "../shell/session";
import { SUBSCRIPTION_STATES, duration, stateWords } from "../words";
import { MERGED_DAYS, MERGED_PROJECTS, RUNNING_SHOWN, readMerged, readRunning } from "./reads";

const WAITING_SHOWN = 3;
const PROVIDER = { claude: "Claude", codex: "Codex" };
export const QUIET = "text-sm text-slate-600 dark:text-slate-300";

export interface HomeProps {
  session: Session;
  asks: Asks;
  /** Null until listItemProjects answers. */
  projects: ItemProject[] | null;
  /** The latest read of the projects failed. */
  projectsFailed: boolean;
  onRetryProjects: () => void;
  subscriptions: Kept<Subscription[]>;
  /** Shows every project again, whatever the picker at the top of the frame says. */
  onEveryProject: () => void;
  onOpen: (path: string) => void;
}

/** A card: loading until its read answers, and what a failed read could not say. What an earlier
 * read answered stays, with its age. */
export function ReadCard<T>({ title, what, read, children }: { title: string; what: string; read: Kept<T>; children: (value: T) => ReactNode }) {
  return (
    <Card role="region" aria-label={title} className="min-w-0">
      <CardHeader className="pb-2">
        <CardTitle>{title}</CardTitle>
      </CardHeader>
      <CardContent className="flex flex-col gap-2 text-slate-900 dark:text-slate-100">
        {read.failed !== null && (
          <Alert variant="destructive" className="flex flex-wrap items-center gap-2">
            <span>
              Could not read {what}.{read.value !== null && read.at !== null && <> This was read <Time at={new Date(read.at).toISOString()} />.</>}
            </span>
            <Button variant="outline" className="h-auto min-h-11" onClick={read.retry}>Retry</Button>
          </Alert>
        )}
        {read.value !== null ? children(read.value) : read.failed === null && <Loading rows={1} />}
      </CardContent>
    </Card>
  );
}

/** One line of a card, all of it the link. */
export const RowLink = ({ path, onOpen, children }: { path: string; onOpen: (path: string) => void; children: ReactNode }) => (
  <li>
    <PageLink
      path={path}
      onOpen={onOpen}
      className="flex min-h-11 flex-col items-stretch justify-center gap-1 rounded border border-slate-200 px-3 py-2 no-underline hover:bg-slate-100 dark:border-slate-700 dark:hover:bg-slate-700"
    >
      {children}
    </PageLink>
  </li>
);
export const Named = ({ id, project, title }: { id: string; project: string; title: string }) => (
  <>
    <span className="text-xs text-slate-500 dark:text-slate-400">
      <InertText value={id} /> · <InertText value={project} />
    </span>
    <span className="font-medium"><InertText value={title} /></span>
  </>
);

export function Home(props: HomeProps) {
  return (
    // An id without a break in it wraps wherever it is shown: the page never scrolls sideways.
    <div className="flex max-w-3xl min-w-0 flex-col gap-3 [overflow-wrap:anywhere]">
      <h1 className="text-xl font-semibold">Home</h1>
      {/* A role the API refuses these reads is asked for none of them. */}
      {canRead(props.session) ? <Cards {...props} /> : <p>Your role does not read this workspace's work.</p>}
    </div>
  );
}

function Cards({ session, asks, projects, projectsFailed, onRetryProjects, subscriptions, onEveryProject, onOpen }: HomeProps) {
  const now = useNow();
  const ws = session.workspace_id;
  // The projects are read with each turn of the frame, and these with them.
  const running = useKeptRead(projects && (() => readRunning(ws, projects)), ws, projects);
  const merged = useKeptRead(projects && (() => readMerged(ws, projects)), ws, projects);
  /** A card that reads by project cannot be read, or not again, while the projects cannot. */
  const byProject = <T,>(read: Kept<T>): Kept<T> =>
    projectsFailed
      ? { ...read, failed: read.failed ?? true, retry: () => { onRetryProjects(); if (read.failed !== null) read.retry(); } }
      : read;

  // A viewer is never asked: like their Inbox, the card has every ask.
  const canBeAsked = session.role !== "viewer";
  const perProject = (projects ?? []).map((p) => ({ id: p.project_id, ...asks.of(p.project_id) }));
  const unanswered = perProject.filter((p) => p.failed);
  const complete = projects !== null && perProject.every((p) => p.asks !== null);
  const open = perProject.flatMap((p) => (p.asks ?? []).map((ask) => ({ ask, project: p.id }))).sort((a, b) => ranked(a.ask, b.ask));
  const waits = canBeAsked ? open.filter(({ ask }) => isYours(session, ask.asked)) : open;
  const ages = (unanswered.length > 0 ? unanswered : perProject).flatMap((p) => (p.at === null ? [] : [p.at]));
  const waiting = byProject<typeof waits>({
    value: complete || (unanswered.length > 0 && waits.length > 0) ? waits : null,
    at: ages.length > 0 ? Math.min(...ages) : null,
    failed: unanswered.length > 0 ? true : null,
    retry: () => unanswered.forEach((p) => asks.retry(p.id)),
  });
  const runs = byProject(running);

  const quiet = complete && open.length === 0 && waiting.failed === null && runs.failed === null && runs.value?.length === 0;
  const elsewhere = open.length - waits.length;
  const whom = canBeAsked ? "you" : "a person";

  const broken = (subscriptions.value ?? []).flatMap((s) => s.credentials.filter((c) => c.state !== "valid").map((c) => ({ ...c, provider: s.provider })));
  // Home counts over every project, so what it leads to in the Inbox shows every project too.
  const openInbox = (path: string) => {
    onEveryProject();
    onOpen(path);
  };

  return (
    <>
      {quiet ? (
        <Card className="flex flex-col gap-1 p-4">
          <p>Nothing is running and nothing waits on you.</p>
          {canBeAsked && <p className={QUIET}>File work with the <code>sortyard-backlog</code> command.</p>}
        </Card>
      ) : (
        <>
          <ReadCard title={`Waiting on ${whom}`} what={`what waits on ${whom}`} read={waiting}>
            {(rows) => (
              <>
                {/* A count is said only once every project has answered. */}
                {complete && <p>{rows.length === 0 ? `Nothing waits on ${whom}.` : `${rows.length} ${rows.length === 1 ? "ask waits" : "asks wait"} on ${whom}.`}</p>}
                {rows.length > 0 && (
                  <ul className="flex flex-col gap-2">
                    {rows.slice(0, WAITING_SHOWN).map(({ ask, project }) => (
                      <RowLink key={`${project} ${ask.item_id}`} path={askPath(ask.item_id)} onOpen={onOpen}>
                        <Named id={ask.item_id} project={project} title={ask.title} />
                        <span className={QUIET}>{askCause(ask)}</span>
                      </RowLink>
                    ))}
                  </ul>
                )}
                {rows.length > WAITING_SHOWN && <PageLink path={screenPath("inbox")} onOpen={openInbox}>See them all in the Inbox</PageLink>}
                {complete && rows.length === 0 && elsewhere > 0 && (
                  <PageLink path={`${screenPath("inbox")}?mine=no`} onOpen={openInbox}>
                    {elsewhere === 1 ? "1 ask waits" : `${elsewhere} asks wait`} on somebody else
                  </PageLink>
                )}
              </>
            )}
          </ReadCard>
          <ReadCard title="Running now" what="what is running" read={runs}>
            {(rows) =>
              rows.length === 0 ? (
                <p>Nothing is running.</p>
              ) : (
                <>
                  <ul className="flex flex-col gap-2">
                    {rows.slice(0, RUNNING_SHOWN).map((r) => (
                      <RowLink key={r.item_id} path={itemPath(r.item_id)} onOpen={onOpen}>
                        <Named id={r.item_id} project={r.project} title={r.title} />
                        <span className={QUIET}>
                          {stateWords(r.state, r.state_kind, r.owner).label}, for {duration(now.getTime() - Date.parse(r.entered_at))}
                        </span>
                      </RowLink>
                    ))}
                  </ul>
                  {rows.length > RUNNING_SHOWN && <p className={QUIET}>The {RUNNING_SHOWN} newest are shown.</p>}
                </>
              )
            }
          </ReadCard>
        </>
      )}
      {/* The subscriptions are the workspace's: a person confined to one project is told whose they are.
       * For anyone else there is no card once a read has said that every one is valid. */}
      {session.project_id !== null ? (
        <Card role="region" aria-label="Subscriptions" className="min-w-0">
          <CardHeader className="pb-2">
            <CardTitle>Subscriptions</CardTitle>
          </CardHeader>
          <CardContent>Set by the workspace's admins.</CardContent>
        </Card>
      ) : (subscriptions.value === null || subscriptions.failed !== null || broken.length > 0) && (
        <ReadCard title="Subscriptions" what="the subscriptions" read={subscriptions}>
          {() => (
            <>
              {broken.length > 0 && (
                <ul className="flex flex-col gap-2">
                  {broken.map((c) => (
                    <li key={`${c.provider}/${c.name}`}>
                      <span className="font-medium">{PROVIDER[c.provider] ?? c.provider}, <InertText value={c.name} /></span>: {SUBSCRIPTION_STATES[c.state]?.label ?? SUBSCRIPTION_STATES.unknown.label}
                    </li>
                  ))}
                </ul>
              )}
              <PageLink path={screenPath("settings", "subscriptions")} onOpen={onOpen}>Open Subscriptions</PageLink>
            </>
          )}
        </ReadCard>
      )}
      <ReadCard title={`Merged, last ${MERGED_DAYS} days`} what="what was merged" read={byProject(merged)}>
        {(rows) =>
          rows.length === 0 ? (
            <p>No project has an item yet.</p>
          ) : (
            <>
              <ul className="flex flex-col gap-2">
                {rows.map((r) => (
                  <RowLink key={r.project} path={mergedPath(r.project)} onOpen={onOpen}>
                    <span className="flex items-center justify-between gap-3">
                      <InertText value={r.project} />
                      <span className="shrink-0 text-lg font-semibold">{r.merged}</span>
                    </span>
                  </RowLink>
                ))}
              </ul>
              <p className={QUIET}>
                Days are counted in UTC.
                {(projects?.length ?? 0) > MERGED_PROJECTS && ` The ${MERGED_PROJECTS} projects with the most open items are shown.`}
              </p>
            </>
          )
        }
      </ReadCard>
    </>
  );
}
