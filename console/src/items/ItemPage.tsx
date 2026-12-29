// The Item screen (/console/items/<id>): what is happening in words, who acts, how long is left,
// what happened before, and the log of its Jobs. A fixed screen: it only reads.
import { useEffect, useState, type ReactNode } from "react";
import { InertText } from "../catalog/text";
import { Badge } from "../components/ui/badge";
import { cn } from "../lib";
import { REVIEWS, ReviewFindings } from "../inbox/Evidence";
import { PageLink } from "../shell/NotFound";
import { useRead } from "../shell/frame-reads";
import { itemPath, type ItemTab } from "../shell/routes";
import { ApiError, Unauthorized, canRead, type Session } from "../shell/session";
import { causeWords, exactTime, stateWords, timeLeft, type Tone } from "../words";
import { askOf, getItem, getItemTimeline, listItemRuns, type Item, type Run, type Timeline as TimelineAnswer } from "./api";
import { Ask } from "./Ask";
import { Failed } from "./Failed";
import { LogTab } from "./LogTab";
import { Timeline } from "./Timeline";

/** The latest answer of a read. A later failure keeps it, and says since when it is old. */
export interface Reading<T> {
  value: T | null;
  at: Date | null;
  error: unknown;
}

const TONES: Record<Tone, string | undefined> = {
  neutral: undefined,
  patina: "border-transparent bg-teal-700 text-white dark:bg-teal-300 dark:text-slate-900",
  lantern: "border-transparent bg-amber-300 text-slate-900 dark:bg-amber-300 dark:text-slate-900",
};

function useReading<T>(read: (() => Promise<T>) | null, key: string, turn: unknown): Reading<T> {
  const [reading, setReading] = useState<Reading<T>>({ value: null, at: null, error: null });
  useRead(read, key, turn, (r) => {
    if (r && "value" in r) setReading({ value: r.value, at: new Date(), error: null });
    else if (r && !(r.error instanceof Unauthorized)) setReading((old) => ({ ...old, error: r.error }));
  });
  return reading;
}

const Fact = ({ label, children }: { label: string; children: ReactNode }) => (
  <div className="flex min-w-0 flex-wrap items-center gap-x-2">
    <dt className="text-slate-500 dark:text-slate-400">{label}</dt>
    <dd className="flex min-w-0 flex-wrap items-center gap-x-3 [overflow-wrap:anywhere]">{children}</dd>
  </div>
);

/** The pull request a stay names: the one an item ended with, as read when it ended (the stay may
 * still carry an earlier one), else the one it worked on. */
function pullIn({ detail }: Run): number | undefined {
  const left = detail.left_open as { pull_number?: unknown } | null | undefined;
  return [left?.pull_number, detail.pull].find((n): n is number => Number.isInteger(n));
}

/** The pull request of the newest run that has one. */
function pullOf(item: Item, runs: Run[]): { number: number; url: string } | null {
  const number = runs.map(pullIn).filter((n) => n !== undefined).at(-1);
  if (number === undefined || !item.repository || !/^[\w.-]+\/[\w.-]+$/.test(item.repository)) return null;
  return { number, url: `https://github.com/${item.repository}/pull/${number}` };
}

function Header({ item, runs, now, tab, mayAnswer, onOpen }: { item: Item; runs: Reading<Run[]>; now: Date; tab: ItemTab; mayAnswer: boolean; onOpen: (path: string) => void }) {
  const words = stateWords(item.state, item.state_kind, item.owner);
  const current = runs.value?.at(-1);
  // The two reads may be of different moments: a limit is shown only for the state shown.
  const run = current && current.left_at === null && current.state === item.state ? current : undefined;
  const pull = pullOf(item, runs.value ?? []);
  const ask = askOf(item);
  const open = item.state !== null && item.state_kind !== "terminal";
  const links = (ids: string[]) => ids.map((id) => <PageLink key={id} path={itemPath(id)} onOpen={onOpen}><InertText value={id} /></PageLink>);
  return (
    <header className="flex min-w-0 flex-col gap-2">
      <h1 className="text-xl font-semibold [overflow-wrap:anywhere]"><InertText value={item.title} /></h1>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
        <Badge className={cn("text-sm", TONES[words.tone])}><InertText value={words.label} /></Badge>
        {words.who && <span>Acts now: <InertText value={words.who} /></span>}
        {open && <span className="font-medium">{run ? timeLeft(run.deadline, now) : runs.error ? "Time left not known" : null}</span>}
      </div>
      {!mayAnswer && (
        <p role="note" className="text-sm text-slate-500 dark:text-slate-400">You can read this item. Your role does not answer or change it.</p>
      )}
      {ask && tab !== "ask" && (
        <div className="flex flex-col items-start gap-1 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-100">
          <p>It waits on a person. {ask.cause !== null && causeWords(ask.cause)}</p>
          <PageLink path={itemPath(item.id, "ask")} onOpen={onOpen}>{mayAnswer ? "Answer" : "See the question"}</PageLink>
        </div>
      )}
      <dl className="flex flex-col gap-x-6 text-sm md:flex-row md:flex-wrap md:items-center">
        <Fact label="Item"><span className="font-mono"><InertText value={item.id} /></span></Fact>
        <Fact label="Project"><InertText value={item.project_id} /></Fact>
        {item.lane && <Fact label="Lane"><InertText value={item.lane} /></Fact>}
        {item.repository && <Fact label="Repository"><InertText value={item.repository} /></Fact>}
        {pull && (
          <Fact label="Pull request">
            <a href={pull.url} target="_blank" rel="noreferrer" className="inline-flex min-h-11 min-w-11 items-center underline">#{pull.number}</a>
          </Fact>
        )}
        {item.blocked_by.length > 0 && <Fact label="Blocked by">{links(item.blocked_by)}</Fact>}
        {item.blocks.length > 0 && <Fact label="Blocks">{links(item.blocks)}</Fact>}
      </dl>
    </header>
  );
}

// An id or a text without a break in it wraps wherever it is on the screen: the page never scrolls sideways.
const PAGE = "flex min-w-0 flex-col [overflow-wrap:anywhere]";

const TABS: { id: ItemTab; label: string }[] = [
  { id: "timeline", label: "Timeline" },
  { id: "log", label: "Log" },
];

export function ItemPage({ session, itemId, tab, tick, onOpen }: {
  session: Session;
  itemId: string;
  tab: ItemTab;
  /** Counts up when the frame reads again: this screen reads again with it. */
  tick: number;
  onOpen: (path: string) => void;
}) {
  const ws = session.workspace_id;
  const [now, setNow] = useState(() => new Date());
  const [again, setAgain] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => document.visibilityState === "visible" && setNow(new Date()), 30_000);
    return () => clearInterval(timer);
  }, []);
  // The frame reads nothing for some roles that may read an item: theirs is read again each minute.
  const turn = `${again} ${canRead(session) ? tick : Math.floor(now.getTime() / 60_000)}`;
  const item = useReading(() => getItem(ws, itemId), ws, turn);
  const runs = useReading(() => listItemRuns(ws, itemId), ws, turn);
  const timeline = useReading<TimelineAnswer>(tab === "timeline" ? () => getItemTimeline(ws, itemId) : null, ws, turn);
  // The roles requestItemChange takes an answer from (sortyard.api.permissions).
  const mayAnswer = session.role === "admin" || session.role === "operator";
  const retry = () => setAgain((n) => n + 1);

  const status = item.error instanceof ApiError ? item.error.status : 0;
  // Gone or refused now, whatever was shown before; any other failure keeps what was read.
  if (item.error !== null && (item.value === null || status === 403 || status === 404))
    return (
      <div className={cn(PAGE, "items-start gap-2")}>
        <h1 className="text-xl font-semibold">Item <InertText value={itemId} /></h1>
        {status === 404 ? (
          <p role="alert">No item <InertText value={itemId} />.</p>
        ) : status === 403 ? (
          <p role="alert">{(item.error as ApiError).reason === "project_scope" ? "This item is in a project you cannot open." : "Your role does not open this item."}</p>
        ) : (
          <Failed what="This item" error={item.error} onRetry={retry} />
        )}
      </div>
    );
  // Of what is on the screen: another tab's read is not made again until that tab is opened.
  const stale = [item, runs, ...(tab === "timeline" ? [timeline] : [])].filter((r) => r.error !== null && r.at !== null).map((r) => r.at!);
  const tabFailed = timeline.value === null && timeline.error !== null ? timeline.error : runs.value === null ? runs.error : null;
  return (
    <div className={cn(PAGE, "gap-4")}>
      {item.value ? (
        <Header item={item.value} runs={runs} now={now} tab={tab} mayAnswer={mayAnswer} onOpen={onOpen} />
      ) : (
        <header className="flex flex-col gap-2">
          <h1 className="text-xl font-semibold">Item <InertText value={itemId} /></h1>
          <p role="status">Loading the item…</p>
        </header>
      )}
      {stale.length > 0 && (
        <p role="status" className="text-sm text-amber-800 dark:text-amber-200">
          Sortyard did not answer the last time. This is from {exactTime(stale.reduce((a, b) => (a < b ? a : b)))}; it is read again by itself.
        </p>
      )}
      <nav aria-label="Item" className="flex gap-1 border-b border-slate-200 dark:border-slate-700">
        {TABS.map((t) => (
          <PageLink key={t.id} path={itemPath(itemId, t.id)} onOpen={onOpen} current={t.id === tab} className="justify-center border-b-2 border-transparent px-3 no-underline aria-[current=page]:border-current aria-[current=page]:font-medium">
            {t.label}
          </PageLink>
        ))}
      </nav>
      {/* What a review found, for who is served its words: they may answer the item. */}
      {tab !== "log" && mayAnswer && runs.value?.some((r) => REVIEWS.includes(r.state) && r.left_at !== null) && (
        <ReviewFindings workspaceId={ws} itemId={itemId} turn={runs.value.at(-1)?.sequence} tick={turn} />
      )}
      {tab === "ask" ? (
        item.value && <Ask item={item.value} mayAnswer={mayAnswer} onOpen={onOpen} />
      ) : tab === "log" ? (
        runs.value ? (
          <LogTab session={session} itemId={itemId} runs={runs.value} onOpen={onOpen} />
        ) : runs.error !== null ? (
          <Failed what="The item's Jobs" error={runs.error} onRetry={retry} />
        ) : (
          <p role="status">Loading the item's Jobs…</p>
        )
      ) : tabFailed !== null ? (
        <Failed what="The timeline" error={tabFailed} onRetry={retry} />
      ) : timeline.value && runs.value ? (
        <Timeline timeline={timeline.value} runs={runs.value} now={now} />
      ) : (
        <p role="status">Loading the timeline…</p>
      )}
    </div>
  );
}

