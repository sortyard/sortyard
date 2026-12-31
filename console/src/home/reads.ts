// What Home reads by project: listRuns (what runs now, and when what ended did), getProjectQueue (what
// is next) and getItemThroughput (what was merged). Of the few items shown, listItemRuns says how long
// one has gone on and getItem which pull request it was merged by.
import { workspacePath } from "../inbox/asks";
import { getItem, listItemRuns } from "../items/api";
import { pullOf } from "../items/pull";
import { Unauthorized, apiGet, type ItemProject } from "../shell/session";

export const RUNNING_SHOWN = 5;
export const NEXT_SHOWN = 5;
export const MERGED_SHOWN = 10;
export const MERGED_DAYS = 7;
/** How far back the last merges are looked for: the most getItemThroughput answers. */
export const MERGED_WITHIN = 90;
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

export async function eachProject<T>(projects: ItemProject[], read: (p: ItemProject) => Promise<T>): Promise<T[]> {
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
const withEnded = (projects: ItemProject[]): ItemProject[] => projects.filter((p) => (p.counts.terminal ?? 0) > 0);

/** The current stay of each item of a project, the newest first, read page by page as they are taken.
 * An ended item's last stay is one too. */
async function* openStays(workspaceId: string, project: string, since?: string): AsyncGenerator<OpenRun> {
  let cursor: string | null = null;
  do {
    const query = new URLSearchParams({ project_id: project, open: "true", ...(since === undefined ? {} : { since }), limit: String(PAGE), ...(cursor === null ? {} : { cursor }) });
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
}

/** The first of the queue: what waits on no other item before what does, then the longest there. The
 * read has every open item: one is in the queue while the scheduler owns it, or before its first run. */
export async function readNext(workspaceId: string, projects: ItemProject[]): Promise<Queued[]> {
  const queues = await eachProject(projects.filter((p) => (p.counts.queue ?? 0) > 0), async (p) => {
    const { items } = await apiGet<{ items: QueueRow[] }>(`${workspacePath(workspaceId)}/projects/${encodeURIComponent(p.project_id)}/queue`);
    return items.filter((i) => i.state === null || i.owner === "scheduler").map((i) => ({ ...i, project: p.project_id }));
  });
  const waits = (i: QueueRow) => Number(i.blocked_by.length > 0);
  return queues.flat().sort((a, b) => waits(a) - waits(b) || b.age_seconds - a.age_seconds).slice(0, NEXT_SHOWN);
}

export const openItems = (p: ItemProject): number => Object.entries(p.counts).reduce((n, [kind, count]) => (kind === "terminal" ? n : n + count), 0);

interface Throughput {
  window_start: string;
  window: { merged: number };
  daily: { date: string; merged: number }[];
  /** Each item that ended in the window, and whether it is one of its merges. */
  ended: { item_id: string; merged: boolean }[];
}
const readThroughput = (workspaceId: string, project: string, days: number): Promise<Throughput> =>
  apiGet(`${workspacePath(workspaceId)}/item-throughput?${new URLSearchParams({ project_id: project, days: String(days) })}`);

export interface Merged {
  /** How many were merged in the last MERGED_DAYS days, today included. */
  lately: number;
  /** The last ones, the newest first. */
  last: (OpenRun & { pull: ReturnType<typeof pullOf> })[];
}

/** The last merges of all the projects together, each with its pull request, and how many the last days had. */
export async function readMerged(workspaceId: string, projects: ItemProject[]): Promise<Merged> {
  const found = await eachProject(withEnded(projects), async ({ project_id }) => {
    const { window_start, daily, ended } = await readThroughput(workspaceId, project_id, MERGED_WITHIN);
    const merged = new Set(ended.filter((i) => i.merged).map((i) => i.item_id));
    const wanted = Math.min(MERGED_SHOWN, merged.size);
    const last = new Map<string, OpenRun>();
    if (wanted > 0)
      for await (const r of openStays(workspaceId, project_id, window_start)) {
        if (r.state_kind === "terminal" && merged.has(r.item_id) && !last.has(r.item_id)) last.set(r.item_id, r);
        if (last.size >= wanted) break;
      }
    return { lately: daily.slice(-MERGED_DAYS).reduce((n, d) => n + d.merged, 0), last: [...last.values()] };
  });
  const last = found.flatMap((f) => f.last).sort(newestFirst).slice(0, MERGED_SHOWN);
  return {
    lately: found.reduce((n, f) => n + f.lately, 0),
    last: await Promise.all(
      last.map(async (r) => {
        const item = await orNull(getItem(workspaceId, r.item_id));
        return { ...r, pull: item && pullOf(item, [item]) };
      }),
    ),
  };
}

export interface ProjectMerges {
  merged: number;
  /** Each UTC day of the window, the newest first. */
  days: { date: string; merged: number }[];
  /** The items that ended in the window, the newest first; `merged` ones are those the number counts. */
  ended: (OpenRun & { merged: boolean })[];
}

/** One project's merges, by the same read as Home's number, and the items that read saw end. It says
 * which of them it counted: which names of an adopted table mean merged is known to the API alone.
 * An item that ended after it is not in the number, so it is not listed either. */
export async function readProjectMerges(workspaceId: string, project: string): Promise<ProjectMerges> {
  const { window, window_start, daily, ended: counted } = await readThroughput(workspaceId, project, MERGED_DAYS);
  const merged = new Map(counted.map((i) => [i.item_id, i.merged]));
  const ended = new Map<string, ProjectMerges["ended"][number]>();
  for await (const r of openStays(workspaceId, project, window_start)) {
    const isMerged = merged.get(r.item_id);
    if (r.state_kind === "terminal" && isMerged !== undefined && !ended.has(r.item_id)) ended.set(r.item_id, { ...r, merged: isMerged });
  }
  return { merged: window.merged, days: [...daily].reverse(), ended: [...ended.values()] };
}

/** The merges of all the projects together. */
export async function readMerges(workspaceId: string, projects: ItemProject[]): Promise<ProjectMerges> {
  const all = await eachProject(withEnded(projects), (p) => readProjectMerges(workspaceId, p.project_id));
  const days = new Map<string, number>();
  for (const d of all.flatMap((m) => m.days)) days.set(d.date, (days.get(d.date) ?? 0) + d.merged);
  return {
    merged: all.reduce((n, m) => n + m.merged, 0),
    days: [...days].map(([date, merged]) => ({ date, merged })).sort((a, b) => b.date.localeCompare(a.date)),
    ended: all.flatMap((m) => m.ended).sort(newestFirst),
  };
}
