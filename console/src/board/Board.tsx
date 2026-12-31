// The Board: the open items of every project the person may read, or of the one picked at the top, in
// four columns by who has to act. Read only: a card leads to its item.
import { InertText } from "../text";
import { Card } from "../components/ui/card";
import { ReadBody, byProject } from "../home/Home";
import { eachProject, openItems } from "../home/reads";
import { workspacePath } from "../inbox/asks";
import { useKeptRead } from "../shell/frame-reads";
import { PageLink } from "../shell/NotFound";
import { itemPath } from "../shell/routes";
import { apiGet, type ItemProject } from "../shell/session";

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

/** The open items of the projects, every page of them, and never the ended ones. */
async function readOpen(workspaceId: string, projects: ItemProject[]): Promise<BoardItem[]> {
  const lists = await eachProject(projects.filter((p) => openItems(p) > 0), ({ project_id: project }) =>
    Promise.all(
      KINDS.map(async (state_kind) => {
        const items: BoardItem[] = [];
        let cursor: string | null = null;
        do {
          const query = new URLSearchParams({ state_kind, ...(cursor === null ? {} : { cursor }) });
          const page: { items: BoardItem[]; next_cursor: string | null } = await apiGet(`${workspacePath(workspaceId)}/projects/${encodeURIComponent(project)}/items?${query}`);
          items.push(...page.items.map((i) => ({ ...i, project })));
          cursor = page.next_cursor;
        } while (cursor !== null);
        return items;
      }),
    ),
  );
  // An item that moved between two reads is in both: it is shown where it was entered last.
  const byId = new Map<string, BoardItem>();
  for (const item of lists.flat(2)) {
    const had = byId.get(item.id);
    if (!had || enteredAt(item) > enteredAt(had)) byId.set(item.id, item);
  }
  return [...byId.values()];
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
  const read = useKeptRead(shown && (() => readOpen(workspaceId, shown)), workspaceId, projects);
  return (
    <div className="flex min-w-0 flex-col gap-3">
      <h1 className="text-xl font-semibold">Board</h1>
      <ReadBody what="the open work" read={byProject(read, projectsFailed, onRetryProjects)}>
        {(items) =>
          items.length === 0 ? (
            <p>{project === "" ? "No open work" : "No open work in this project"}</p>
          ) : (
            <div className="flex items-start gap-3 overflow-x-auto">
              {COLUMNS.map(([title, kind]) => {
                const cards = items.filter((i) => kindOf(i) === kind);
                return (
                  <section key={kind} aria-label={title} className="flex w-64 shrink-0 flex-col gap-2 [overflow-wrap:anywhere]">
                    <h2 className="flex items-center justify-between text-sm font-semibold">
                      <span>{title}</span>
                      <span className="text-xs font-normal">{cards.length}</span>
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
