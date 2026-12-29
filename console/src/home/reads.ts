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
export interface Merged {
  project: string;
  merged: number;
}

async function eachProject<T>(projects: ItemProject[], read: (p: ItemProject) => Promise<T>): Promise<T[]> {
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
      const page: { items: Omit<OpenRun, "project">[]; next_cursor: string | null } = await apiGet(`${workspacePath(workspaceId)}/runs?${query}`);
      for (const r of page.items)
        if (r.state_kind === "work" && r.owner !== "person" && !runs.has(r.item_id)) runs.set(r.item_id, { ...r, project: p.project_id });
      cursor = page.next_cursor;
    } while (cursor !== null && runs.size < wanted);
    return [...runs.values()];
  });
  return found.flat().sort((a, b) => Date.parse(b.entered_at) - Date.parse(a.entered_at)).slice(0, RUNNING_SHOWN + 1);
}

const openItems = (p: ItemProject): number => Object.entries(p.counts).reduce((n, [kind, count]) => (kind === "terminal" ? n : n + count), 0);

/** What each of the projects with the most open items merged in the last days. */
export const readMerged = (workspaceId: string, projects: ItemProject[]): Promise<Merged[]> =>
  eachProject([...projects].sort((a, b) => openItems(b) - openItems(a)).slice(0, MERGED_PROJECTS), async (p) => {
    const query = new URLSearchParams({ project_id: p.project_id, days: String(MERGED_DAYS) });
    const { window } = await apiGet<{ window: { merged: number } }>(`${workspacePath(workspaceId)}/item-throughput?${query}`);
    return { project: p.project_id, merged: window.merged };
  });
