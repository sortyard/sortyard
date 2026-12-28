// The open asks of every project the person may read (listProjectAsks), read once for the whole frame:
// the count in the navigation, the Inbox and an ask's page all show the same answer.
import { useMemo, useState } from "react";
import { useRead } from "../shell/frame-reads";
import { Unauthorized, apiGet, type ItemProject, type Session } from "../shell/session";
import { causeWords } from "../words";

export interface Ask {
  item_id: string;
  title: string;
  state: string;
  entered_at: string;
  asked: string[];
  held: number;
  held_ids: string[];
  blockers: string[];
  /** When the default answer applies; null when none does; absent from an API that does not say. */
  deadline?: string | null;
  cause: string | null;
  answers: string[];
  acting?: string;
}

/** One project's asks as last read. A read that fails keeps what an earlier one answered. */
export interface ProjectAsks {
  asks: Ask[] | null;
  at: number | null;
  failed: boolean;
}

export interface Asks {
  of: (project: string) => ProjectAsks;
  /** How many wait in all; null until every project has answered, and while one's read fails. */
  count: number | null;
  /** Reads one project again. */
  retry: (project: string) => void;
}

const NOT_READ: ProjectAsks = { asks: null, at: null, failed: false };
/** How many projects are read at once. */
const AT_ONCE = 4;

export const workspacePath = (workspaceId: string): string => `/v1/workspaces/${encodeURIComponent(workspaceId)}`;

// Every project is read, not only those whose `decision` count is above zero: an escalated item is
// counted under `need`, and an ask of a queued or an ended item under `queue` or `terminal`, so no
// count of listItemProjects tells whether a project asks something.
export function useAsks(workspaceId: string, projects: ItemProject[] | null): Asks {
  const [read, setRead] = useState<Readonly<Record<string, ProjectAsks>>>({});
  const of = (project: string) => (Object.hasOwn(read, project) ? read[project] : NOT_READ);
  const readOne = async (project: string) => {
    try {
      const { asks } = await apiGet<{ asks: Ask[] }>(`${workspacePath(workspaceId)}/projects/${encodeURIComponent(project)}/asks`);
      setRead((r) => ({ ...r, [project]: { asks, at: Date.now(), failed: false } }));
    } catch (e) {
      if (e instanceof Unauthorized) return;
      setRead((r) => ({ ...r, [project]: { ...(Object.hasOwn(r, project) ? r[project] : NOT_READ), failed: true } }));
    }
  };
  const turn = useMemo(() => ({}), [projects]);
  useRead(
    projects &&
      (async () => {
        const left = projects.map((p) => p.project_id);
        const next = async () => {
          for (let p = left.shift(); p !== undefined; p = left.shift()) await readOne(p);
        };
        await Promise.all(Array.from({ length: AT_ONCE }, next));
      }),
    workspaceId,
    turn,
    () => {},
  );
  const all = (projects ?? []).map((p) => of(p.project_id));
  const known = projects !== null && all.every((p) => p.asks !== null && !p.failed);
  return {
    of,
    count: known ? all.reduce((n, p) => n + (p.asks?.length ?? 0), 0) : null,
    retry: (project) => {
      setRead((r) => ({ ...r, [project]: { ...of(project), failed: false } }));
      void readOne(project);
    },
  };
}

/** Why an ask waits, in words. One with no cause is no question of the item's workflow: the item
 * ended with its Job left behind, or waits for a model to have room. */
export function askCause(ask: Ask): string {
  if (ask.cause !== null) return causeWords(ask.cause);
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
