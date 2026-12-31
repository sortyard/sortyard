// What Home reads by project: listRuns (what runs now, and when what ended did), getProjectQueue (what
// is next) and getItemThroughput (what was merged; getItemTimeline says it of an item that ended before
// the days that read covers). Of the few items shown, listItemRuns says how long one has gone on and
// getItem which pull request it was merged by.
import { workspacePath } from "../inbox/asks";
import { getItem, getItemTimeline, listItemRuns } from "../items/api";
import { pullOf } from "../items/pull";
import { Unauthorized, apiGet, type ItemProject } from "../shell/session";

export const RUNNING_SHOWN = 5;
export const NEXT_SHOWN = 5;
export const MERGED_SHOWN = 10;
export const MERGED_DAYS = 7;
/** The most days getItemThroughput answers for. */
const COUNTED_DAYS = 90;
/** The project whose items only prove an install: on Home it shows when it is picked. */
const CANARY = "canary";
/** How many projects are read at once. */
const AT_ONCE = 4;
/** The most stays listRuns answers at a time. */
const PAGE = 500;

export interface OpenRun {
  project: string;
  item_id: string;
  title: string;
  state: string;
  state_kind: string;
  owner: string | null;
  entered_at: string;
}
interface RunsPage {
  items: Omit<OpenRun, "project">[];
  next_cursor: string | null;
}
/** The projects Home is about, given the one picked ("" for none): picking narrows nothing else. */
export const onHome = (projects: ItemProject[], picked: string): ItemProject[] => projects.filter((p) => p.project_id !== CANARY || picked === CANARY);

/** Whose answers a read over these projects has: another workspace's, or those with or without the
 * canary, are never shown in their place. */
export const readOf = (workspaceId: string, projects: ItemProject[] | null): string =>
  `${workspaceId} ${projects?.some((p) => p.project_id === CANARY) ?? false}`;

export async function eachProject<P, T>(projects: P[], read: (p: P) => Promise<T>): Promise<T[]> {
  const answers: T[] = [];
  let next = 0;
  const reader = async () => {
    while (next < projects.length) {
      const i = next++;
      answers[i] = await read(projects[i]);
    }
  };
  await Promise.all(Array.from({ length: AT_ONCE }, reader));
  return answers;
}

const working = (p: ItemProject): number => p.counts.work ?? 0;
/** The projects in which an item has ended. */
export const withEnded = (projects: ItemProject[]): string[] => projects.filter((p) => (p.counts.terminal ?? 0) > 0).map((p) => p.project_id);

/** The current stay of each item of a project, the newest first, read page by page as they are taken.
 * An ended item's last stay is one too. */
async function* openStays(workspaceId: string, project: string): AsyncGenerator<OpenRun> {
  let cursor: string | null = null;
  do {
    const query = new URLSearchParams({ project_id: project, open: "true", limit: String(PAGE), ...(cursor === null ? {} : { cursor }) });
    const page: RunsPage = await apiGet(`${workspacePath(workspaceId)}/runs?${query}`);
    for (const r of page.items) yield { ...r, project };
    cursor = page.next_cursor;
  } while (cursor !== null);
}

/** A detail of one row: one that cannot be read is left out, and the row stays. */
const orNull = <T,>(read: Promise<T>): Promise<T | null> =>
  read.catch((error: unknown) => {
    if (error instanceof Unauthorized) throw error;
    return null;
  });

export interface Running extends OpenRun {
  /** When the item's first stay began; null when that could not be read. */
  began_at: string | null;
}

const newestFirst = (a: OpenRun, b: OpenRun) => Date.parse(b.entered_at) - Date.parse(a.entered_at);

/** The items in work, the newest stay first: one more than is shown, when there are more. An ended
 * item's last stay is open too, and one a person owns waits on them: neither runs. So a project is
 * read until as many are found as it has in work, and one with none in work is not read. */
export async function readRunning(workspaceId: string, projects: ItemProject[]): Promise<Running[]> {
  const found = await eachProject(projects.filter((p) => working(p) > 0), async (p) => {
    const wanted = Math.min(RUNNING_SHOWN + 1, working(p));
    // By item: a stay that begins between two pages moves the rest on by one.
    const runs = new Map<string, OpenRun>();
    for await (const r of openStays(workspaceId, p.project_id)) {
      if (r.state_kind === "work" && r.owner !== "person" && !runs.has(r.item_id)) runs.set(r.item_id, r);
      if (runs.size >= wanted) break;
    }
    return [...runs.values()];
  });
  const newest = found.flat().sort(newestFirst).slice(0, RUNNING_SHOWN + 1);
  return Promise.all(newest.map(async (r) => ({ ...r, began_at: (await orNull(listItemRuns(workspaceId, r.item_id)))?.[0]?.entered_at ?? null })));
}

export interface Queued {
  project: string;
  id: string;
  title: string;
}
interface QueueRow extends Omit<Queued, "project"> {
  state: string | null;
  owner: string | null;
  age_seconds: number;
  blocked_by: string[];
  /** Those of `blocked_by` that ended without a merge. */
  ended_blockers: Record<string, string>;
}

/** The first of the queue. Each project's items keep the order its queue has them in: no time in the
 * read says it. Between projects, one that waits on no open item goes first, then the one longest there.
 * The read has every open item: one is in the queue while the scheduler owns it, or before its first run. */
export async function readNext(workspaceId: string, projects: ItemProject[]): Promise<Queued[]> {
  const queues = await eachProject(projects.filter((p) => (p.counts.queue ?? 0) > 0), async (p) => {
    const { items } = await apiGet<{ items: QueueRow[] }>(`${workspacePath(workspaceId)}/projects/${encodeURIComponent(p.project_id)}/queue`);
    return items.filter((i) => i.state === null || i.owner === "scheduler").map((i) => ({ ...i, project: p.project_id }));
  });
  const waits = (i: QueueRow) => Number(i.blocked_by.some((id) => !Object.hasOwn(i.ended_blockers, id)));
  const next: Queued[] = [];
  while (next.length < NEXT_SHOWN) {
    const [first] = queues.filter((q) => q.length > 0).sort(([a], [b]) => waits(a) - waits(b) || b.age_seconds - a.age_seconds);
    if (first === undefined) break;
    next.push(...first.splice(0, 1));
  }
  return next;
}

export const openItems = (p: ItemProject): number => Object.entries(p.counts).reduce((n, [kind, count]) => (kind === "terminal" ? n : n + count), 0);

interface Throughput {
  window_start: string;
  /** Each UTC day of the window, the oldest first. */
  daily: { date: string; merged: number }[];
  /** Each item that ended in the window, and whether it is one of its merges. */
  ended: { item_id: string; merged: boolean }[];
}

/** An item that ended, and whether by a merge. */
export interface Ended extends OpenRun {
  merged: boolean;
}

/** Those known to have merged or not, by workspace and item: that never changes once an item ended. */
const known = new Map<string, boolean>();
/** Whether an item that ended was merged, by its own ledger: a state's name does not say it. */
async function wasMerged(workspaceId: string, item: string): Promise<boolean> {
  const key = `${workspaceId} ${item}`;
  const before = known.get(key);
  if (before !== undefined) return before;
  const { items } = await getItemTimeline(workspaceId, item);
  const merged = items.some((e) => (e.facts?.lifecycle as { kind?: unknown } | null | undefined)?.kind === "merged");
  known.set(key, merged);
  return merged;
}

type EndedStay = OpenRun & { merged: boolean | null };

/** What ended in one project, the newest first. `merged` is null for what ended before the days the
 * read counted. An item that ended after that read is in no number, so it is left out. */
async function* endedStays(workspaceId: string, project: string, { window_start, ended }: Throughput): AsyncGenerator<EndedStay, undefined> {
  const counted = new Map(ended.map((i) => [i.item_id, i.merged]));
  const seen = new Set<string>();
  for await (const r of openStays(workspaceId, project)) {
    if (r.state_kind !== "terminal" || seen.has(r.item_id)) continue;
    seen.add(r.item_id);
    const merged = counted.get(r.item_id) ?? null;
    if (merged !== null || Date.parse(r.entered_at) < Date.parse(window_start)) yield { ...r, merged };
  }
}

/** The merges of the last MERGED_DAYS days by UTC day, the newest first, and all that ended in the
 * projects, however long ago, the newest first and read only as far as it is taken. */
async function readEnded(workspaceId: string, projects: string[]): Promise<{ days: Throughput["daily"]; ended: AsyncGenerator<Ended> }> {
  const found = await eachProject(projects, async (project) => {
    const counted: Throughput = await apiGet(`${workspacePath(workspaceId)}/item-throughput?${new URLSearchParams({ project_id: project, days: String(COUNTED_DAYS) })}`);
    const stays = endedStays(workspaceId, project, counted);
    return { daily: counted.daily.slice(-MERGED_DAYS), stays, head: (await stays.next()).value };
  });
  const days = new Map<string, number>();
  for (const d of found.flatMap((f) => f.daily)) days.set(d.date, (days.get(d.date) ?? 0) + d.merged);

  async function* ended(): AsyncGenerator<Ended> {
    for (;;) {
      const some: EndedStay[] = [];
      while (some.length < AT_ONCE) {
        const [first] = found.flatMap((f) => (f.head ? [{ of: f, head: f.head }] : [])).sort((a, b) => newestFirst(a.head, b.head));
        if (first === undefined) break;
        some.push(first.head);
        first.of.head = (await first.of.stays.next()).value;
      }
      if (some.length === 0) return;
      yield* await Promise.all(some.map(async (r) => ({ ...r, merged: r.merged ?? (await wasMerged(workspaceId, r.item_id)) })));
    }
  }
  return { days: [...days].map(([date, merged]) => ({ date, merged })).sort((a, b) => b.date.localeCompare(a.date)), ended: ended() };
}
const inAll = (days: Throughput["daily"]): number => days.reduce((n, d) => n + d.merged, 0);

export interface Merged {
  /** How many were merged in the last MERGED_DAYS days, today included. */
  lately: number;
  /** The last ones, however long ago, the newest first. */
  last: (OpenRun & { pull: ReturnType<typeof pullOf> })[];
}

/** The last merges of all the projects together, each with its pull request, and how many the last days had. */
export async function readMerged(workspaceId: string, projects: ItemProject[]): Promise<Merged> {
  const { days, ended } = await readEnded(workspaceId, withEnded(projects));
  const last: OpenRun[] = [];
  for await (const r of ended) {
    if (r.merged) last.push(r);
    if (last.length >= MERGED_SHOWN) break;
  }
  return {
    lately: inAll(days),
    last: await Promise.all(
      last.map(async (r) => {
        const item = await orNull(getItem(workspaceId, r.item_id));
        return { ...r, pull: item && pullOf(item, [item]) };
      }),
    ),
  };
}

export interface Merges {
  /** How many were merged in the last MERGED_DAYS days: the same number as Home's. */
  merged: number;
  /** Each of those UTC days, the newest first. */
  days: { date: string; merged: number }[];
  /** The items that ended in those days, the newest first; `merged` ones are those the number counts. */
  ended: Ended[];
  /** The merges before those days, the newest first, as many as were asked for. */
  earlier: Ended[];
  /** There are more of them. */
  more: boolean;
}

/** The merges of the projects together: those of the last days, and `wanted` of the ones before. */
export async function readMerges(workspaceId: string, projects: string[], wanted: number): Promise<Merges> {
  const { days, ended: all } = await readEnded(workspaceId, projects);
  const first = days.at(-1)?.date ?? "";
  const ended: Ended[] = [];
  const earlier: Ended[] = [];
  for await (const r of all) {
    if (new Date(r.entered_at).toISOString().slice(0, 10) >= first) ended.push(r);
    else if (r.merged) earlier.push(r);
    if (earlier.length > wanted) break;
  }
  return { merged: inAll(days), days, ended, earlier: earlier.slice(0, wanted), more: earlier.length > wanted };
}
