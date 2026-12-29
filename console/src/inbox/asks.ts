// The open asks of every project the person may read (listProjectAsks), read once for the whole frame:
// the count in the navigation, the Inbox and an ask's page all show the same answer.
import { useEffect, useRef, useState } from "react";
import { Unauthorized, apiGet, type ItemProject, type Session } from "../shell/session";
import { causeWords } from "../words";

export interface Ask {
  item_id: string;
  title: string;
  state: string;
  entered_at: string;
  /** The item's stay the ask was read in: its entered_at. */
  stay_entered_at: string | null;
  asked: string[];
  held: number;
  held_ids: string[];
  blockers: string[];
  /** When the default answer applies; null when none does; absent from an API that does not say. */
  deadline?: string | null;
  /** The cause its answers are looked up by, and why it stopped as that was recorded. */
  cause: string | null;
  stop_cause: string | null;
  answers: string[];
  acting?: string;
}

/** One project's asks as last read. A read that fails keeps what an earlier one answered. */
export interface ProjectAsks {
  asks: Ask[] | null;
  at: number | null;
  failed: boolean;
  /** A read of it is under way, or waits for its turn. */
  reading: boolean;
}

export interface Asks {
  of: (project: string) => ProjectAsks;
  /** How many wait in all; null until every project has answered, and while one's read fails. */
  count: number | null;
  /** Reads one project again. */
  retry: (project: string) => void;
}

const NOT_READ: ProjectAsks = { asks: null, at: null, failed: false, reading: false };
/** How many projects are read at once. */
const AT_ONCE = 4;

export const workspacePath = (workspaceId: string): string => `/v1/workspaces/${encodeURIComponent(workspaceId)}`;

// Only a project that has an open ask is read (`asks` of listItemProjects: its `decision` count
// leaves out an escalated item, which counts under `need`). Every read, a refresh's and a retry's
// too, waits its turn in one queue, so no more than AT_ONCE are ever under way.
export function useAsks(workspaceId: string, projects: ItemProject[] | null): Asks {
  const [read, setRead] = useState<Readonly<Record<string, ProjectAsks>>>({});
  const of = (project: string) => (Object.hasOwn(read, project) ? read[project] : NOT_READ);
  const put = (project: string, change: Partial<ProjectAsks>) =>
    setRead((r) => ({ ...r, [project]: { ...(Object.hasOwn(r, project) ? r[project] : NOT_READ), ...change } }));
  // `listed`: the projects last read. A read under way for one found since to have no ask is
  // `superseded`: it keeps its place until it answers, and what it answers is dropped.
  const newQueue = () => ({ workspaceId, listed: [] as string[], waiting: [] as string[], running: new Map<string, { superseded: boolean }>() });
  const queue = useRef<ReturnType<typeof newQueue>>(null!);
  queue.current ??= newQueue();

  const pump = (q = queue.current) => {
    while (q === queue.current && q.running.size < AT_ONCE) {
      // One read of a project at a time: asked for again meanwhile, it is read once more after.
      const at = q.waiting.findIndex((p) => !q.running.has(p));
      if (at < 0) return;
      const [project] = q.waiting.splice(at, 1);
      const mine = { superseded: false };
      q.running.set(project, mine);
      void apiGet<{ asks: Ask[] }>(`${workspacePath(q.workspaceId)}/projects/${encodeURIComponent(project)}/asks`)
        .then(
          ({ asks }) => ({ asks, at: Date.now(), failed: false }),
          (e: unknown) => ({ failed: !(e instanceof Unauthorized) }),
        )
        .then((change) => {
          q.running.delete(project);
          if (q !== queue.current) return;
          if (!mine.superseded) put(project, { ...change, reading: q.waiting.includes(project) });
          pump(q);
        });
    }
  };
  const ask = (project: string) => {
    const { waiting } = queue.current;
    if (!waiting.includes(project)) waiting.push(project);
    put(project, { reading: true });
    pump();
  };
  const noAsks = (project: string) => {
    const q = queue.current;
    q.waiting = q.waiting.filter((p) => p !== project);
    const running = q.running.get(project);
    if (running) running.superseded = true;
    put(project, { asks: [], at: Date.now(), failed: false, reading: false });
  };

  useEffect(() => {
    if (queue.current.workspaceId !== workspaceId) {
      queue.current = newQueue();
      setRead({});
    }
    if (projects === null) queue.current.waiting = [];
    else {
      // Those without an ask first, so that none of them takes a turn. One no longer listed has none.
      const now = projects.map((p) => p.project_id);
      for (const id of queue.current.listed) if (!now.includes(id)) noAsks(id);
      queue.current.listed = now;
      for (const p of projects) if (p.asks === 0) noAsks(p.project_id);
      for (const p of projects) if (p.asks !== 0) ask(p.project_id);
    }
  }, [workspaceId, projects]);

  const all = (projects ?? []).map((p) => of(p.project_id));
  const known = projects !== null && all.every((p) => p.asks !== null && !p.failed);
  return {
    of,
    count: known ? all.reduce((n, p) => n + (p.asks?.length ?? 0), 0) : null,
    retry: (project) => {
      // What an earlier read answered is still said to be old until this one answers.
      if (of(project).asks === null) put(project, { failed: false });
      ask(project);
    },
  };
}

/** Why an ask waits, in words. One with no cause is no question of the item's workflow: the item
 * ended with its Job left behind, or waits for a model to have room. */
export function askCause(ask: Ask): string {
  const cause = ask.stop_cause ?? ask.cause;
  if (cause !== null) return causeWords(cause);
  if (ask.acting !== undefined) return "It needs an answer from a person.";
  return ask.state === "merged" || ask.state === "withdrawn"
    ? "It ended, and its worker Job could not be removed."
    : "It waits for model capacity.";
}

/** Whether the ask is the person's: their role is among those asked by now. */
export const isYours = (session: Session, asked: readonly string[]): boolean => asked.includes(session.role);

/** Who can answer, for a person who is not asked. */
export function whoCanAnswer(session: Session, asked: readonly string[]): string {
  if (asked.length === 1 && asked[0] === "admin") return "Only an admin can answer this one.";
  // An admin is asked only once the ask has waited two hours (sortyard.kernel.asks REROUTE).
  if (session.role === "admin" && asked.length === 1 && asked[0] === "operator")
    return "A member can answer. An admin can too once it has waited two hours.";
  if (asked.length > 0 && !asked.includes("operator") && !asked.includes("admin")) return `Only ${asked.join(" or ")} can answer this one.`;
  return "An admin or member can answer.";
}
