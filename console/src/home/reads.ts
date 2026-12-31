// What Home reads by project: listRuns (what runs now) and getItemThroughput (what was merged).
import { workspacePath } from "../inbox/asks";
import { apiGet, type ItemProject } from "../shell/session";

export const RUNNING_SHOWN = 5;
export const MERGED_DAYS = 7;
export const MERGED_PROJECTS = 10;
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
export interface Merged {
  project: string;
  merged: number;
}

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

/** The items in work, the newest stay first: one more than is shown, when there are more. An ended
 * item's last stay is open too, and one a person owns waits on them: neither runs. So a project is
 * read until as many are found as it has in work, and one with none in work is not read. */
export async function readRunning(workspaceId: string, projects: ItemProject[]): Promise<OpenRun[]> {
  const found = await eachProject(projects.filter((p) => working(p) > 0), async (p) => {
    const wanted = Math.min(RUNNING_SHOWN + 1, working(p));
    // By item: a stay that begins between two pages moves the rest on by one.
    const runs = new Map<string, OpenRun>();
    let cursor: string | null = null;
    do {
      const query = new URLSearchParams({ project_id: p.project_id, open: "true", limit: String(PAGE), ...(cursor === null ? {} : { cursor }) });
      const page: RunsPage = await apiGet(`${workspacePath(workspaceId)}/runs?${query}`);
      for (const r of page.items)
        if (r.state_kind === "work" && r.owner !== "person" && !runs.has(r.item_id)) runs.set(r.item_id, { ...r, project: p.project_id });
      cursor = page.next_cursor;
    } while (cursor !== null && runs.size < wanted);
    return [...runs.values()];
  });
  return found.flat().sort((a, b) => Date.parse(b.entered_at) - Date.parse(a.entered_at)).slice(0, RUNNING_SHOWN + 1);
}

export const openItems = (p: ItemProject): number => Object.entries(p.counts).reduce((n, [kind, count]) => (kind === "terminal" ? n : n + count), 0);

interface Throughput {
  window_start: string;
  window: { merged: number };
  daily: { date: string; merged: number }[];
  /** Each item that ended in the window, and whether it is one of its merges. */
  ended: { item_id: string; merged: boolean }[];
}
const readThroughput = (workspaceId: string, project: string): Promise<Throughput> =>
  apiGet(`${workspacePath(workspaceId)}/item-throughput?${new URLSearchParams({ project_id: project, days: String(MERGED_DAYS) })}`);

/** What each of the projects with the most open items merged in the last days. */
export const readMerged = (workspaceId: string, projects: ItemProject[]): Promise<Merged[]> =>
  eachProject([...projects].sort((a, b) => openItems(b) - openItems(a)).slice(0, MERGED_PROJECTS), async (p) => ({
    project: p.project_id,
    merged: (await readThroughput(workspaceId, p.project_id)).window.merged,
  }));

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
  const { window, window_start, daily, ended: counted } = await readThroughput(workspaceId, project);
  const merged = new Map(counted.map((i) => [i.item_id, i.merged]));
  const ended = new Map<string, ProjectMerges["ended"][number]>();
  let cursor: string | null = null;
  do {
    // An ended item's last stay is open.
    const query = new URLSearchParams({ project_id: project, open: "true", since: window_start, limit: String(PAGE), ...(cursor === null ? {} : { cursor }) });
    const page: RunsPage = await apiGet(`${workspacePath(workspaceId)}/runs?${query}`);
    for (const r of page.items) {
      const isMerged = merged.get(r.item_id);
      if (r.state_kind === "terminal" && isMerged !== undefined && !ended.has(r.item_id)) ended.set(r.item_id, { ...r, project, merged: isMerged });
    }
    cursor = page.next_cursor;
  } while (cursor !== null);
  return { merged: window.merged, days: [...daily].reverse(), ended: [...ended.values()] };
}
