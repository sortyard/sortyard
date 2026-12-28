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
