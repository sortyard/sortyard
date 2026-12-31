// The Board: the open items of every project the person may read, or of the one picked at the top, in
// four columns by who has to act. Read only: a card leads to its item.
import { useRef } from "react";
import { InertText } from "../text";
import { Card } from "../components/ui/card";
import { ReadBody, byProject } from "../home/Home";
import { eachProject, openItems } from "../home/reads";
import { workspacePath } from "../inbox/asks";
import { useKeptRead } from "../shell/frame-reads";
import { PageLink } from "../shell/NotFound";
import { itemPath } from "../shell/routes";
import { Unauthorized, apiGet, type ItemProject } from "../shell/session";

interface BoardItem {
  id: string;
  title: string;
  /** Null, as its kind and time are, until its first run opens. */
  state: string | null;
  state_kind: string | null;
  owner: string | null;
  entered_at: string | null;
  project: string;
}

const COLUMNS: [title: string, kind: string][] = [
  ["Waiting on a person", "decision"],
  ["In work", "work"],
  ["Waiting on something else", "need"],
  ["Queued", "queue"],
];
const KINDS = ["decision", "need", "work", "queue"];
/** What a person owns waits on them in any state, whatever its kind. */
const kindOf = (i: BoardItem) => (i.owner === "person" ? "decision" : (i.state_kind ?? "queue"));

const enteredAt = (i: BoardItem) => (i.entered_at === null ? 0 : Date.parse(i.entered_at));

/** What one list (a project's items of one kind) answered last, and when. */
type Answered = Map<string, { items: BoardItem[]; at: number }>;
interface OpenWork {
  items: BoardItem[];
  /** A list could not be read: `items` has what it answered before, if anything, and may lack some. */
  partial: boolean;
  /** When the oldest of those earlier answers was read. */
  at: number | null;
}

/** The open items of the projects, every page of them, and never the ended ones. A list that fails
 * leaves the others; the read itself fails only when there is nothing to show from any. */
async function readOpen(workspaceId: string, projects: ItemProject[], answered: Answered): Promise<OpenWork> {
  const errors: unknown[] = [];
  const ages: number[] = [];
  let some = false;
  const readList = async (project: string, state_kind: string): Promise<BoardItem[]> => {
    const key = JSON.stringify([project, state_kind]);
    const items: BoardItem[] = [];
    try {
      let cursor: string | null = null;
      do {
        const query = new URLSearchParams({ state_kind, ...(cursor === null ? {} : { cursor }) });
        const page: { items: BoardItem[]; next_cursor: string | null } = await apiGet(`${workspacePath(workspaceId)}/projects/${encodeURIComponent(project)}/items?${query}`);
        items.push(...page.items.map((i) => ({ ...i, project })));
        cursor = page.next_cursor;
      } while (cursor !== null);
      answered.set(key, { items, at: Date.now() });
      some = true;
      return items;
    } catch (error) {
      if (error instanceof Unauthorized) throw error;
      errors.push(error);
      const before = answered.get(key);
      if (before) ages.push(before.at);
      some ||= before !== undefined || items.length > 0;
      return before?.items ?? items;
    }
  };
  const lists = await eachProject(projects.filter((p) => openItems(p) > 0), (p) => Promise.all(KINDS.map((kind) => readList(p.project_id, kind))));
  if (errors.length > 0 && !some) throw errors[0];
  // An item that moved between two reads is in both: it is shown where it was entered last.
  const byId = new Map<string, BoardItem>();
  for (const item of lists.flat(2)) {
    const had = byId.get(item.id);
    if (!had || enteredAt(item) > enteredAt(had)) byId.set(item.id, item);
  }
  return { items: [...byId.values()], partial: errors.length > 0, at: ages.length > 0 ? Math.min(...ages) : null };
}

/** "3d 4h", "5m 2s": the two largest units of a length of time. */
function age(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  const parts = [[Math.floor(s / 86400), "d"], [Math.floor(s / 3600) % 24, "h"], [Math.floor(s / 60) % 60, "m"], [s % 60, "s"]] as const;
  return parts.filter(([n]) => n > 0).slice(0, 2).map(([n, unit]) => `${n}${unit}`).join(" ") || "0s";
}

function ItemCard({ item, onOpen }: { item: BoardItem; onOpen: (path: string) => void }) {
  const facts = [item.owner, item.entered_at && age(Date.now() - enteredAt(item))].filter(Boolean).join(" · ");
  return (
    <PageLink path={itemPath(item.id)} onOpen={onOpen} className="block no-underline">
      <Card className="flex flex-col gap-1 p-3 text-xs text-slate-600 dark:text-slate-300">
        <span><InertText value={item.id} /> · <InertText value={item.project} /></span>
        <span className="text-sm font-medium text-slate-900 dark:text-slate-100"><InertText value={item.title} /></span>
        {item.state !== null && <span><InertText value={item.state} /></span>}
        {facts !== "" && <span><InertText value={facts} /></span>}
      </Card>
    </PageLink>
  );
}

export function Board({ workspaceId, projects, projectsFailed, onRetryProjects, project, onOpen }: {
  workspaceId: string;
  /** Null until listItemProjects answers. */
  projects: ItemProject[] | null;
  projectsFailed: boolean;
  onRetryProjects: () => void;
  /** The project picked at the top of the frame, "" for all. */
  project: string;
  onOpen: (path: string) => void;
}) {
  // The projects are read with each turn of the frame, and the items with them.
  const shown = projects && projects.filter((p) => project === "" || p.project_id === project);
  const answered = useRef<Answered>(new Map());
  const read = useKeptRead(shown && (() => readOpen(workspaceId, shown, answered.current)), workspaceId, projects);
  const partial = read.value?.partial === true;
  const work = partial ? { ...read, at: read.value!.at, failed: read.failed ?? true } : read;
  return (
    <div className="flex min-w-0 flex-col gap-3">
      <h1 className="text-xl font-semibold">Board</h1>
      <ReadBody what={partial ? "all of the open work" : "the open work"} read={byProject(work, projectsFailed, onRetryProjects)}>
        {({ items }) =>
          items.length === 0 ? (
            // Nothing is said of what could not be read.
            !partial && <p>{project === "" ? "No open work" : "No open work in this project"}</p>
          ) : (
            <div className="flex items-start gap-3 overflow-x-auto">
              {COLUMNS.map(([title, kind]) => {
                const cards = items.filter((i) => kindOf(i) === kind);
                return (
                  <section key={kind} aria-label={title} className="flex w-64 shrink-0 flex-col gap-2 [overflow-wrap:anywhere]">
                    <h2 className="flex items-center justify-between text-sm font-semibold">
                      <span>{title}</span>
                      {!partial && <span className="text-xs font-normal">{cards.length}</span>}
                    </h2>
                    {cards.map((i) => <ItemCard key={i.id} item={i} onOpen={onOpen} />)}
                  </section>
                );
              })}
            </div>
          )
        }
      </ReadBody>
    </div>
  );
}
