import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { InertText } from "../catalog/text";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { Select } from "../components/ui/select";
import { itemPath } from "../shell/routes";
import { Unauthorized, rememberPage, type Session } from "../shell/session";
import { clockTime, exactTime, stateWords } from "../words";
import { getItemLog, settled, type LogLine, type Run } from "./api";
import { Failed } from "./Failed";

// The owners whose stays run a worker Job (sortyard.lane.worker, Launcher.owners): these have a log.
const JOB_OWNERS: ReadonlySet<string> = new Set([
  "executor", "reviewer", "spec-writer", "designer", "design-reviewer", "author", "delivery-reviewer", "command-runner",
]);
const PASSED_MS = 1_000;
/** A stage that passed the item on with no Job (the design of an item that holds no risk): its owner
 * answered the dispatch at once, sooner than any Job starts and ends. What moved the item on says
 * so: a stay that a request closed as soon (a withdrawal, a question) may have a Job that still
 * writes. So may a stay that goes on under an earlier dispatch, however short it is. */
const passedOn = (r: Run, next: Run | undefined): boolean =>
  next?.cause === "outcome" && r.sequence === r.dispatch && r.left_at !== null && Date.parse(r.left_at) - Date.parse(r.entered_at) < PASSED_MS;
/** How often a log that grows is read, and one whose run has ended and that brought no new line. */
export const FOLLOW_MS = 2_000;
const LATE_MS = 10_000;
/** The most lines one answer has (sortyard.kernel.store LOG_PAGE). */
const PAGE = 1_000;
const BACKOFF_MAX_MS = 60_000;

/** The item's Jobs, newest first: each run's latest stay. */
export function jobsOf(runs: Run[]): Run[] {
  const jobs = new Map<number, Run>();
  runs.forEach((r, i) => {
    if (r.dispatch !== null && r.owner !== null && JOB_OWNERS.has(r.owner) && !passedOn(r, runs[i + 1])) jobs.set(r.dispatch, r);
  });
  return [...jobs.values()].sort((a, b) => b.dispatch! - a.dispatch!);
}

interface Log {
  lines: LogLine[];
  /** The first answer is in. */
  read: boolean;
  /** More is kept than was read so far. */
  more: boolean;
  end: "complete" | "incomplete" | null;
  error: unknown;
  /** The last read failed after others did not: it is tried again. */
  lost: boolean;
}
const NOTHING: Log = { lines: [], read: false, more: false, end: null, error: null, lost: false };

/** Reads one Job's log to its end, a page at a time, and goes on while it may still grow. */
function useLog(ws: string, itemId: string, dispatch: number, running: boolean, attempt: number): Log {
  const [log, setLog] = useState(NOTHING);
  const live = useRef(running);
  live.current = running;
  useEffect(() => {
    let on = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let after = 0;
    let read = false;
    let failures = 0;
    setLog(NOTHING);
    const later = (ms: number) => {
      timer = setTimeout(() => (document.visibilityState === "visible" ? void next() : later(ms)), ms);
    };
    const next = async () => {
      try {
        const page = await getItemLog(ws, itemId, dispatch, after);
        if (!on) return;
        const more = page.lines.length >= PAGE && !page.complete && !page.incomplete;
        after = page.next;
        failures = 0;
        read = true;
        const end = page.incomplete ? "incomplete" : page.complete ? "complete" : null;
        setLog((l) => ({ lines: page.lines.length ? [...l.lines, ...page.lines] : l.lines, read: true, more, end, error: null, lost: false }));
        // A page with lines may not be the last one kept: the next is read at once.
        if (more) void next();
        else if (end === null) later(live.current || page.lines.length > 0 ? FOLLOW_MS : LATE_MS);
      } catch (error) {
        if (!on || error instanceof Unauthorized) return;
        const again = read && !settled(error);
        setLog((l) => ({ ...l, error, lost: again }));
        if (again) later(Math.min(BACKOFF_MAX_MS, FOLLOW_MS * 2 ** failures++));
      }
    };
    void next();
    return () => {
      on = false;
      clearTimeout(timer);
    };
  }, [ws, itemId, dispatch, attempt]);
  return log;
}

const CHUNK = 100;
const LINE_PX = 20;

const Chunk = memo(function Chunk({ lines, wrap }: { lines: LogLine[]; wrap: boolean }) {
  return lines.map((l) => (
    <div key={l.seq} className={wrap ? "break-words whitespace-pre-wrap" : "w-max whitespace-pre"}>
      <span className="text-slate-500 select-none dark:text-slate-400">{`${clockTime(l.at)} ${l.container} `}</span>
      <InertText value={l.text} />
    </div>
  ));
}, (a, b) => a.wrap === b.wrap && a.lines.length === b.lines.length && a.lines[0] === b.lines[0] && a.lines.at(-1) === b.lines.at(-1));

/** The lines, only those near what is on screen in the page: a log may have tens of thousands. */
function Lines({ lines, wrap, find, following, onFollowing, jump }: {
  lines: LogLine[];
  wrap: boolean;
  /** What the lines were searched for. */
  find: string;
  following: boolean;
  onFollowing: (on: boolean) => void;
  /** Counts up on each tap of "Jump to end". */
  jump: number;
}) {
  const box = useRef<HTMLDivElement>(null);
  const last = useRef(0);
  const heights = useRef(new Map<number, { lines: number; px: number }>());
  const [top, setTop] = useState(0);
  const chunks = useMemo(() => Array.from({ length: Math.ceil(lines.length / CHUNK) }, (_, i) => lines.slice(i * CHUNK, (i + 1) * CHUNK)), [lines]);
  const view = box.current?.clientHeight || 600;
  // Other lines, or the same laid out another way, have other heights.
  const layout = useRef("");
  if (layout.current !== `${wrap} ${find}`) {
    layout.current = `${wrap} ${find}`;
    heights.current.clear();
  }
  // A chunk not on the page keeps the height it had (in proportion, when lines were added to it),
  // or has the height of as many short lines.
  const tall = chunks.map((c, i) => {
    const known = heights.current.get(i);
    return known ? (known.px * c.length) / known.lines : c.length * LINE_PX;
  });
  // Heights not measured yet may add up to less than was scrolled: then the end is what is on screen.
  const from = Math.min(top, Math.max(0, tall.reduce((a, b) => a + b, 0) - view));
  let y = 0;
  const placed = chunks.map((c, i) => {
    const shown = y + tall[i] >= from - view && y <= from + 2 * view;
    y += tall[i];
    return { lines: c, height: tall[i], shown };
  });
  useLayoutEffect(() => {
    const el = box.current!;
    el.querySelectorAll<HTMLElement>("[data-chunk]").forEach((c) => {
      const i = Number(c.dataset.chunk);
      if (c.offsetHeight > 0 && c.dataset.shown) heights.current.set(i, { lines: chunks[i].length, px: c.offsetHeight });
    });
    if (!following) return;
    el.scrollTop = el.scrollHeight;
    last.current = el.scrollTop;
    setTop(el.scrollTop);
  }, [lines, wrap, following, jump, top]);
  return (
    <div
      ref={box}
      role="log"
      aria-label="Log"
      aria-live="off"
      tabIndex={0}
      onScroll={() => {
        const el = box.current!;
        const up = el.scrollTop < last.current;
        last.current = el.scrollTop;
        setTop(el.scrollTop);
        // A scroll up stops it, however short; one the browser made (the box grew) ends at the
        // very end. Back near the end it follows on. Lines that came change nothing.
        const left = el.scrollHeight - el.scrollTop - el.clientHeight;
        if (up && left > 1) onFollowing(false);
        else if (left < 2 * LINE_PX) onFollowing(true);
      }}
      className="h-[60dvh] min-w-0 overflow-auto rounded-lg border border-slate-200 bg-white p-2 font-mono text-xs leading-5 outline-none focus-visible:ring-2 focus-visible:ring-slate-400 dark:border-slate-700 dark:bg-slate-950"
    >
      {placed.map((c, i) => (
        <div key={i} data-chunk={i} data-shown={c.shown || undefined} style={c.shown ? undefined : { height: c.height }}>
          {c.shown && <Chunk lines={c.lines} wrap={wrap} />}
        </div>
      ))}
    </div>
  );
}

function JobLog({ ws, itemId, job }: { ws: string; itemId: string; job: Run }) {
  // The run is open. Once it is not, its Job may still write (an item withdrawn, a run that a
  // request interrupted): only the log says that its Job has ended.
  const running = job.left_at === null;
  const [attempt, setAttempt] = useState(0);
  const log = useLog(ws, itemId, job.dispatch!, running, attempt);
  // Null until what is kept has been read: a log that has ended by then is shown from its start.
  const [chosen, setFollowing] = useState<boolean | null>(running || null);
  const following = chosen === true;
  const caughtUp = log.read && !log.more;
  useEffect(() => {
    if (chosen === null && caughtUp) setFollowing(log.end === null);
  }, [chosen, caughtUp, log.end]);
  const [jump, setJump] = useState(0);
  const [wrap, setWrap] = useState(true);
  const [find, setFind] = useState("");
  const [copied, setCopied] = useState<string | null>(null);
  const wanted = find.trim().toLowerCase();
  const lines = useMemo(() => (wanted ? log.lines.filter((l) => l.text.toLowerCase().includes(wanted)) : log.lines), [log.lines, wanted]);

  if (log.error !== null && !log.lost) return <Failed what="The log" error={log.error} onRetry={() => setAttempt((n) => n + 1)} />;
  if (!log.read) return <p role="status">Loading the log…</p>;
  // The kernel's own last line of a log that is over what it keeps of one run.
  const cut = log.lines.some((l) => l.container === "sortyard" && l.text.startsWith("[log truncated"));
  const incomplete =
    log.end === "incomplete"
      ? "The log is incomplete: its Job was gone before its last lines were read."
      : cut
        ? "The log is incomplete: the Job wrote more than Sortyard keeps."
        : log.end === null && !running
          ? "The log is not complete yet: this run has ended, and its Job's last lines are not in."
          : null;
  const live = log.end === null;
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(lines.map((l) => `${l.at} ${l.container} ${l.text}`).join("\n"));
      setCopied("Copied.");
    } catch {
      setCopied("The browser did not allow the copy.");
    }
  };
  return (
    <div className="flex min-w-0 flex-col gap-2">
      {incomplete && <p role="status" className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-100">{incomplete}</p>}
      {log.lost && <p role="status" className="text-sm text-amber-800 dark:text-amber-200">The connection was lost. Trying again…</p>}
      {log.lines.length === 0 ? (
        // Not "it wrote nothing yet": the lines of some stages' Jobs are kept only once the Job has ended.
        <p>{live ? "No line of this Job is in yet." : "This Job wrote nothing."}</p>
      ) : (
        <>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <Input aria-label="Find in the log" placeholder="Find in the log" value={find} onChange={(e) => setFind(e.target.value)} className="h-11 md:max-w-64" />
            <Button variant="outline" className="h-11" aria-pressed={wrap} onClick={() => setWrap(!wrap)}>Wrap lines</Button>
            <Button variant="outline" className="h-11" onClick={() => void copy()}>Copy</Button>
            <Button
              variant="outline"
              className="h-11"
              onClick={() => {
                setFollowing(true);
                setJump((n) => n + 1);
              }}
            >
              Jump to end
            </Button>
          </div>
          <p role="status" className="text-sm text-slate-500 dark:text-slate-400">
            {[
              log.more ? "Loading more…" : live ? (following ? "Live: following the log." : "Live: not following. Jump to end to follow again.") : null,
              wanted ? `${lines.length} of ${log.lines.length} lines have it.` : null,
              copied,
            ].filter(Boolean).join(" ")}
          </p>
          <Lines lines={lines} wrap={wrap} find={wanted} following={following} onFollowing={setFollowing} jump={jump} />
        </>
      )}
    </div>
  );
}

const jobName = (j: Run) => `Run ${j.dispatch}: ${stateWords(j.state, j.state_kind).label}${j.attempt === null ? "" : `, attempt ${j.attempt}`} (${exactTime(new Date(j.entered_at))})`;

/** The log of one of the item's Jobs: the one the address names (`?job=`), else the newest, which
 * the address then names: a Job that starts later does not take the log from a reader, and a
 * reload shows the same one. */
export function LogTab({ session, itemId, runs, onOpen }: { session: Session; itemId: string; runs: Run[]; onOpen: (path: string) => void }) {
  const jobs = jobsOf(runs);
  const asked = new URLSearchParams(window.location.search).get("job");
  const job = jobs.find((j) => String(j.dispatch) === asked) ?? jobs[0];
  const pathOf = (dispatch: number) => `${itemPath(itemId, "log")}?job=${dispatch}`;
  const shown = job ? String(job.dispatch) : null;
  useEffect(() => {
    if (shown === null || shown === asked) return;
    history.replaceState(history.state, "", pathOf(Number(shown)));
    rememberPage();
  }, [shown, asked]);
  if (!job) return <p>No Job has run for this item yet.</p>;
  const pick = (dispatch: number) => onOpen(pathOf(dispatch));
  return (
    <div className="flex min-w-0 flex-col gap-3">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <label htmlFor="job-picker">Job</label>
        <Select id="job-picker" value={String(job.dispatch)} onChange={(e) => pick(Number(e.target.value))} className="h-11 flex-1 md:max-w-md">
          {jobs.map((j) => (
            <option key={j.dispatch} value={String(j.dispatch)}>{jobName(j)}</option>
          ))}
        </Select>
        {job !== jobs[0] && jobs[0].left_at === null && (
          <Button variant="outline" className="h-11" onClick={() => pick(jobs[0].dispatch!)}>A newer Job is running: show it</Button>
        )}
      </div>
      <JobLog key={job.dispatch} ws={session.workspace_id} itemId={itemId} job={job} />
    </div>
  );
}
