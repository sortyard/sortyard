// Home (`/console/`): what waits for the person, what runs, what is next and what was merged. Each part
// reads on its own, so one that is slow or fails leaves the others.
import type { ReactNode } from "react";
import { InertText, safeHttpUrl } from "../text";
import { Alert } from "../components/ui/alert";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Loading } from "../components/ui/loading";
import { Time } from "../components/ui/time";
import { askCause, isYours, type Asks } from "../inbox/asks";
import { ranked, useNow } from "../inbox/Inbox";
import { useKeptRead, type Kept } from "../shell/frame-reads";
import { PageLink } from "../shell/NotFound";
import { askPath, everyAskPath, itemPath, mergedPath } from "../shell/routes";
import { canRead, type ItemProject, type Session } from "../shell/session";
import { duration, relativeTime, stateWords } from "../words";
import { MERGED_DAYS, RUNNING_SHOWN, readMerged, readNext, readOf, readRunning, type Merged } from "./reads";

const WAITING_SHOWN = 3;
export const QUIET = "text-sm text-slate-600 dark:text-slate-300";

export interface HomeProps {
  session: Session;
  asks: Asks;
  /** Those Home is about (`onHome`); null until listItemProjects answers. */
  projects: ItemProject[] | null;
  /** The latest read of the projects failed. */
  projectsFailed: boolean;
  onRetryProjects: () => void;
  onOpen: (path: string) => void;
}

/** What a read answered: loading until it does, and what a failed one could not say. What an earlier
 * read answered stays, with its age. */
export function ReadBody<T>({ what, read, children }: { what: string; read: Kept<T>; children: (value: T) => ReactNode }) {
  return (
    <>
      {read.failed !== null && (
        <Alert variant="destructive" className="flex flex-wrap items-center gap-2">
          <span>
            Could not read {what}.{read.value !== null && read.at !== null && <> This was read <Time at={new Date(read.at).toISOString()} />.</>}
          </span>
          <Button variant="outline" className="h-auto min-h-11" onClick={read.retry}>Retry</Button>
        </Alert>
      )}
      {read.value !== null ? children(read.value) : read.failed === null && <Loading rows={1} />}
    </>
  );
}
export function ReadCard<T>({ title, ...body }: { title: string; what: string; read: Kept<T>; children: (value: T) => ReactNode }) {
  return (
    <Card role="region" aria-label={title} className="min-w-0">
      <CardHeader className="pb-2">
        <CardTitle>{title}</CardTitle>
      </CardHeader>
      <CardContent className="flex flex-col gap-2 text-slate-900 dark:text-slate-100">
        <ReadBody {...body} />
      </CardContent>
    </Card>
  );
}
/** What is read by project cannot be read, or not again, while the projects cannot. */
export const byProject = <T,>(read: Kept<T>, projectsFailed: boolean, onRetryProjects: () => void): Kept<T> =>
  projectsFailed
    ? { ...read, failed: read.failed ?? true, retry: () => { onRetryProjects(); if (read.failed !== null) read.retry(); } }
    : read;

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
      {canRead(props.session) ? <Parts {...props} /> : <p>Your role does not read this workspace's work.</p>}
    </div>
  );
}

function Parts({ session, asks, projects, projectsFailed, onRetryProjects, onOpen }: HomeProps) {
  const now = useNow();
  const ws = session.workspace_id;
  // The projects are read with each turn of the frame, and these with them.
  const of = readOf(ws, projects);
  const running = useKeptRead(projects && (() => readRunning(ws, projects)), of, projects);
  const next = useKeptRead(projects && (() => readNext(ws, projects)), of, projects);
  const merged = useKeptRead(projects && (() => readMerged(ws, projects)), of, projects);
  const ofProjects = <T,>(read: Kept<T>) => byProject(read, projectsFailed, onRetryProjects);

  // A viewer is never asked: like their Inbox, the card has every ask.
  const canBeAsked = session.role !== "viewer";
  const perProject = (projects ?? []).map((p) => ({ id: p.project_id, ...asks.of(p.project_id) }));
  const unanswered = perProject.filter((p) => p.failed);
  const complete = projects !== null && perProject.every((p) => p.asks !== null);
  const open = perProject.flatMap((p) => (p.asks ?? []).map((ask) => ({ ask, project: p.id }))).sort((a, b) => ranked(a.ask, b.ask));
  const waits = canBeAsked ? open.filter(({ ask }) => isYours(session, ask.asked)) : open;
  const ages = (unanswered.length > 0 ? unanswered : perProject).flatMap((p) => (p.at === null ? [] : [p.at]));
  const waiting = ofProjects<typeof waits>({
    value: complete || (unanswered.length > 0 && waits.length > 0) ? waits : null,
    at: ages.length > 0 ? Math.min(...ages) : null,
    failed: unanswered.length > 0 ? true : null,
    retry: () => unanswered.forEach((p) => asks.retry(p.id)),
  });
  const elsewhere = open.length - waits.length;
  const whom = canBeAsked ? "you" : "a person";

  return (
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
            {rows.length > WAITING_SHOWN && <PageLink path={everyAskPath()} onOpen={onOpen}>See them all in the Inbox</PageLink>}
            {complete && rows.length === 0 && elsewhere > 0 && (
              <PageLink path={everyAskPath(false)} onOpen={onOpen}>
                {elsewhere === 1 ? "1 ask waits" : `${elsewhere} asks wait`} on somebody else
              </PageLink>
            )}
          </>
        )}
      </ReadCard>
      <ReadCard title="Running now" what="what is running" read={ofProjects(running)}>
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
                      {r.began_at !== null && <> ({duration(now.getTime() - Date.parse(r.began_at))} in all)</>}
                    </span>
                  </RowLink>
                ))}
              </ul>
              {rows.length > RUNNING_SHOWN && <p className={QUIET}>The {RUNNING_SHOWN} newest are shown.</p>}
            </>
          )
        }
      </ReadCard>
      <ReadCard title="Next" what="what is next" read={ofProjects(next)}>
        {(rows) =>
          rows.length === 0 ? (
            <p>Nothing is queued.</p>
          ) : (
            <ul className="flex flex-col gap-2">
              {rows.map((r) => (
                <RowLink key={r.id} path={itemPath(r.id)} onOpen={onOpen}>
                  <Named id={r.id} project={r.project} title={r.title} />
                </RowLink>
              ))}
            </ul>
          )
        }
      </ReadCard>
      <ReadCard title="Merged" what="what was merged" read={ofProjects(merged)}>
        {({ lately, last }) => (
          <>
            {last.length === 0 && <p>Nothing was merged yet.</p>}
            {last.length > 0 && (
              <ul className="flex flex-col gap-2">
                {last.map((r) => (
                  <MergedRow key={r.item_id} row={r} now={now} onOpen={onOpen} />
                ))}
              </ul>
            )}
            {(lately > 0 || last.length > 0) && (
              <PageLink path={mergedPath()} onOpen={onOpen}>
                {lately > 0 ? `${lately} merged in the last ${MERGED_DAYS} days` : "See all that was merged"}
              </PageLink>
            )}
          </>
        )}
      </ReadCard>
    </>
  );
}

/** Two links side by side: the item, and the pull request it was merged by. */
function MergedRow({ row, now, onOpen }: { row: Merged["last"][number]; now: Date; onOpen: (path: string) => void }) {
  const url = row.pull && safeHttpUrl(row.pull.url);
  return (
    <li className="flex items-center gap-3 rounded border border-slate-200 px-3 py-2 dark:border-slate-700">
      <PageLink path={itemPath(row.item_id)} onOpen={onOpen} className="flex min-w-0 flex-1 flex-col items-stretch justify-center gap-1 no-underline">
        <Named id={row.item_id} project={row.project} title={row.title} />
        <span className={QUIET}>{relativeTime(new Date(row.entered_at), now)}</span>
      </PageLink>
      {row.pull && url && (
        <a href={url} target="_blank" rel="noreferrer" aria-label={`Pull request #${row.pull.number}`} className="inline-flex min-h-11 min-w-11 shrink-0 items-center justify-center underline">
          #{row.pull.number}
        </a>
      )}
    </li>
  );
}
