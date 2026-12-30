// What the Item screen reads: getItem, getItemTimeline, listItemRuns and getItemLog, as served.
import { ApiError, apiGet } from "../shell/session";

export interface Item {
  id: string;
  project_id: string;
  title: string;
  lane: string | null;
  repository: string | null;
  blocked_by: string[];
  blocks: string[];
  state: string | null;
  state_kind: string | null;
  owner: string | null;
  question?: { cause: string; answers: string[] } | null;
  /** Why it stopped: in a decision, on a person, on model capacity an operator was told of, or
   * ended with Jobs that could not be cleaned up. */
  stop?: { fired: { cause: string; outcome?: string } } | null;
}

/** Why the item stopped. The question's cause says which answers it takes: a stop the workflow lists
 * none for takes a limit's, so there the cause recorded as it stopped is the one to say. */
export function stopCause({ question, stop }: { question?: { cause: string } | null; stop?: { fired: { cause?: string; outcome?: string } } | null }): string | null {
  const recorded = stop?.fired.cause === "outcome" ? stop.fired.outcome : stop?.fired.cause;
  const asked = question?.cause;
  return (asked === undefined || asked === "limit" ? recorded : undefined) ?? asked ?? null;
}

/** What the item asks a person, as `listProjectAsks` has it of one item; null while it asks nothing.
 * (That a blocker was withdrawn is not in getItem.) */
export function askOf(item: Item): { cause: string | null; answers: string[] } | null {
  const fired = item.stop?.fired;
  const person = item.state === "escalated" || item.owner === "person";
  // A decision is answered in the same pass, by the policy: any other stop is a person's.
  if (!person && (!fired || item.state_kind === "decision")) return null;
  return { cause: stopCause(person ? item : { stop: item.stop }), answers: item.question?.answers ?? [] };
}

/** Whether an attempt at the item is under way, whatever it waits on now, so that a person may start
 * it over (SY-DEC-049): at work, waiting on a need that is no person's answer, or queued again for a
 * slot after a build. */
export function underWay(item: { state_kind: string | null; owner: string | null }, runs: { state: string }[]): boolean {
  if (item.owner === "person") return false;
  if (item.state_kind === "queue") return runs.some((r) => r.state === "building");
  return item.state_kind === "work" || item.state_kind === "need";
}

/** One stay of the item in a state. The stays of one `dispatch` are one run: a stay a question
 * interrupted goes on under the same dispatch. */
export interface Run {
  sequence: number;
  state: string;
  state_kind: string;
  owner: string | null;
  entered_at: string;
  left_at: string | null;
  dispatch: number | null;
  attempt: number | null;
  deadline: string | null;
  detail: Record<string, unknown>;
  /** The run has a worker Job, as Sortyard recorded it. */
  job: boolean;
}

export interface ItemEvent {
  id: string;
  ts: string;
  transition: { name: string; from?: string | null; to?: string | null };
  facts: Record<string, unknown>;
}

export interface Timeline {
  items: ItemEvent[];
  definitions?: { "state-table"?: { scope: string; version: number | null } | null } | null;
}

export interface LogLine {
  seq: number;
  container: string;
  at: string;
  text: string;
}

export interface LogPage {
  lines: LogLine[];
  next: number;
  complete: boolean;
  incomplete: boolean;
}

const itemUrl = (workspaceId: string, id: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}/items/${encodeURIComponent(id)}`;

export const getItem = (ws: string, id: string) => apiGet<Item>(itemUrl(ws, id));
export const getItemTimeline = (ws: string, id: string) => apiGet<Timeline>(`${itemUrl(ws, id)}/timeline`);
export const listItemRuns = async (ws: string, id: string) => (await apiGet<{ items: Run[] }>(`${itemUrl(ws, id)}/runs`)).items;
export const getItemLog = (ws: string, id: string, dispatch: number, after: number) =>
  apiGet<LogPage>(`${itemUrl(ws, id)}/log?dispatch=${dispatch}&after=${after}`);

/** Why a read failed, as a person reads it. */
export const problem = (e: unknown): string => (e instanceof ApiError ? (e.detail ?? `Sortyard answered ${e.status}.`) : "Sortyard is not answering.");
/** An answer that asking again does not change: refused, or not there. */
export const settled = (e: unknown): boolean => e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 408 && e.status !== 429;
