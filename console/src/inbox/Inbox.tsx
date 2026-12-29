// The Inbox: every open ask of the projects the person may read, what holds up most first.
import { useEffect, useState } from "react";
import { InertText } from "../catalog/text";
import { Alert } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Loading } from "../components/ui/loading";
import { Time } from "../components/ui/time";
import { PageLink } from "../shell/NotFound";
import { askPath } from "../shell/routes";
import type { ItemProject, Session } from "../shell/session";
import { answerWords, defaultWords, heldWords } from "../words";
import { askCause, isYours, whoCanAnswer, type Ask, type Asks } from "./asks";

export interface InboxProps {
  session: Session;
  asks: Asks;
  /** Null until listItemProjects answers. */
  projects: ItemProject[] | null;
  /** The latest read of the projects failed. */
  projectsFailed: boolean;
  onRetryProjects: () => void;
  /** The project picked at the top of the frame ("" for all): the Inbox shows only its asks. */
  project: string;
  onProject: (id: string) => void;
  onOpen: (path: string) => void;
}

/** The time now, moving on while a screen counts down. */
export function useNow(): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const timer = setInterval(() => setNow(new Date()), 30_000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

/** What holds up most first, then the oldest. */
export const ranked = (a: Ask, b: Ask) => b.held - a.held || Date.parse(a.entered_at) - Date.parse(b.entered_at) || a.item_id.localeCompare(b.item_id);

function Row({ ask, project, session, now, onOpen }: { ask: Ask; project: string; session: Session; now: Date; onOpen: (path: string) => void }) {
  const left = defaultWords(ask.deadline, now);
  return (
    <li>
      <PageLink
        path={askPath(ask.item_id)}
        onOpen={onOpen}
        className="flex min-h-11 flex-col items-stretch gap-1 no-underline rounded-lg border border-slate-200 bg-white p-3 break-words hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-800 dark:hover:bg-slate-700"
      >
        <span className="text-xs break-all text-slate-500 dark:text-slate-400">
          <InertText value={ask.item_id} /> · <InertText value={project} />
        </span>
        <span className="font-medium"><InertText value={ask.title} /></span>
        <span>{askCause(ask)}</span>
        <span className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-slate-600 dark:text-slate-300">
          <Badge className={ask.held > 0 ? "border-transparent bg-amber-300 text-slate-900 dark:border-transparent dark:bg-amber-300 dark:text-slate-900" : undefined}>{heldWords(ask.held)}</Badge>
          {left && <span>{left}</span>}
        </span>
        {ask.answers.length > 0 && (
          <span className="text-sm text-slate-600 dark:text-slate-300">Answers: {ask.answers.map((a) => answerWords(a).button).join(", ")}</span>
        )}
        {!isYours(session, ask.asked) && <span className="text-sm text-slate-600 dark:text-slate-300">{whoCanAnswer(session, ask.asked)}</span>}
      </PageLink>
    </li>
  );
}

export function Inbox({ session, asks, projects, projectsFailed, onRetryProjects, project, onProject, onOpen }: InboxProps) {
  const now = useNow();
  // A viewer is never asked: they have no "Mine", and see every ask.
  const canBeAsked = session.role !== "viewer";
  // The filter is in the address, so a reload and the way back from an ask show the same.
  // It is read from there each time: the frame shows this again whenever the address changes.
  const [, setTurn] = useState(0);
  const mine = canBeAsked && new URLSearchParams(window.location.search).get("mine") !== "no";
  const showMine = (on: boolean) => {
    const url = new URL(window.location.href);
    if (on) url.searchParams.delete("mine");
    else url.searchParams.set("mine", "no");
    history.replaceState(history.state, "", url.pathname + url.search + url.hash);
    setTurn((n) => n + 1);
  };

  const shown = (projects ?? []).map((p) => p.project_id).filter((id) => project === "" || id === project);
  const reads = shown.map((id) => ({ id, ...asks.of(id) }));
  const rows = reads
    .flatMap((r) => (r.asks ?? []).map((ask) => ({ ask, project: r.id })))
    .sort((a, b) => ranked(a.ask, b.ask));
  const visible = mine ? rows.filter((r) => isYours(session, r.ask.asked)) : rows;
  const unread = reads.filter((r) => r.failed && r.asks === null);
  const loading = projects === null ? !projectsFailed : reads.some((r) => r.asks === null && !r.failed);
  // What is shown is older than it should be: its latest read failed.
  const stale = reads.filter((r) => r.failed && r.asks !== null);
  const oldest = Math.min(...(stale.length ? stale : reads).flatMap((r) => (r.at === null ? [] : [r.at])));
  const retry = () => {
    if (projectsFailed) onRetryProjects();
    for (const r of stale) asks.retry(r.id);
  };

  return (
    // An id without a break in it wraps wherever it is shown: the page never scrolls sideways.
    <div className="flex max-w-3xl min-w-0 flex-col gap-3 [overflow-wrap:anywhere]">
      <h1 className="text-xl font-semibold">Inbox</h1>
      <div className="flex flex-wrap items-center gap-2">
        {canBeAsked && (
          <Button variant="outline" className="h-auto min-h-11 aria-pressed:border-amber-400 aria-pressed:bg-amber-100 dark:aria-pressed:border-amber-400 dark:aria-pressed:bg-amber-950" aria-pressed={mine} onClick={() => showMine(!mine)}>
            Mine
          </Button>
        )}
        {project !== "" && (
          <Button variant="outline" className="h-auto min-h-11 min-w-0 break-all whitespace-normal" onClick={() => onProject("")}>
            Only {project}. Show every project
          </Button>
        )}
      </div>
      {(stale.length > 0 || (projectsFailed && projects !== null)) && (
        <Alert className="flex flex-wrap items-center gap-2">
          <span>Could not refresh.{Number.isFinite(oldest) && <> This was read <Time at={new Date(oldest).toISOString()} />.</>}</span>
          <Button variant="outline" className="h-11" onClick={retry}>Retry</Button>
        </Alert>
      )}
      {projects === null && projectsFailed && (
        <Alert variant="destructive" className="flex flex-wrap items-center gap-2">
          <span>The projects could not be read, so what waits is not known.</span>
          <Button variant="outline" className="h-11" onClick={onRetryProjects}>Retry</Button>
        </Alert>
      )}
      {unread.map((r) => (
        <Alert key={r.id} variant="destructive" className="flex flex-wrap items-center gap-2">
          <span className="break-all">Could not read asks for {r.id}.</span>
          <Button variant="outline" className="h-11" onClick={() => asks.retry(r.id)}>Retry</Button>
        </Alert>
      ))}
      {visible.length > 0 && (
        <ul aria-label="Asks" className="flex flex-col gap-2">
          {visible.map((r) => (
            <Row key={`${r.project} ${r.ask.item_id}`} {...r} session={session} now={now} onOpen={onOpen} />
          ))}
        </ul>
      )}
      {loading && <Loading />}
      {!loading && projects !== null && unread.length === 0 && visible.length === 0 && (
        rows.length === 0 ? (
          <p>{project === "" ? "Nothing is waiting on a person." : `Nothing in ${project} is waiting on a person.`}</p>
        ) : (
          <div className="flex flex-col items-start gap-2">
            <p>Nothing is waiting on you. {rows.length === 1 ? "1 ask waits" : `${rows.length} asks wait`} on somebody else.</p>
            <Button variant="outline" className="h-11" onClick={() => showMine(false)}>Show every ask</Button>
          </div>
        )
      )}
    </div>
  );
}
