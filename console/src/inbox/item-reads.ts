// What an ask's page reads of its item: the shapes it uses of getItem, listItemRuns, getItemFindings,
// getItemLog and listItemRequests.
import { apiGet, apiSend } from "../shell/session";
import { workspacePath } from "./asks";

export interface Item {
  id: string;
  project_id: string;
  title: string;
  repository: string | null;
  spec: Record<string, unknown> | null;
  scope?: { repositories?: unknown; paths?: unknown } | null;
  blocked_by: string[];
  state: string | null;
  state_kind: string | null;
  owner: string | null;
  entered_at: string | null;
  detail: Record<string, unknown>;
  question?: { cause: string; answers: string[] } | null;
  stop: { phase: string | null; log?: string | null; fired: { cause?: string; outcome?: string } } | null;
}
export interface Run {
  sequence: number;
  state: string;
  state_kind: string;
  owner: string | null;
  limit: string | null;
  cause: string;
  entered_at: string;
  left_at: string | null;
  dispatch: number | null;
  attempt: number | null;
  deadline: string | null;
  detail: Record<string, unknown>;
}
export interface Findings {
  open: number | null;
  /** Whether what the reviewer and the fixer wrote is served to this caller. */
  words?: string;
  rounds: FindingRound[];
}
export interface FindingRound {
  round: number;
  kind: string;
  open: number | null;
  findings: Finding[];
  /** Those outside the item's scope, which no fix was sent. */
  noticed?: Finding[];
  /** Why a delivery review judged as it did: a reviewer's words, as those of a finding. */
  reason?: string;
}
export interface Finding {
  index: number;
  kind: string | null;
  /** What the fixer answered: null for no valid answer, absent before a fix. */
  answer?: string | null;
  /** The finding it conflicts with. */
  with?: number;
  /** A person's answer that closed it. */
  closed?: string;
  /** What the reviewer wrote, and why the fixer answered so: another model's words, shown as inert
   * text and nowhere else (never in an address, in storage or in a notification). */
  key?: string;
  file?: string;
  text?: string;
  reason?: string;
}
export interface LogLine {
  seq: number;
  container: string;
  at: string;
  text: string;
}
interface LogPage {
  lines: LogLine[];
  next: number;
}
export interface ItemRequest {
  id: string;
  answer: string;
  reason: string | null;
  by: { kind?: unknown; id?: unknown };
  sent_at: string;
  delivered: { at: string; sequence: number | null } | null;
  picked_up: { at: string; dispatch: number } | null;
}

/** What the API puts in the place of a text that is not checked for secrets yet: it is, in seconds. */
export const UNCHECKED = "withheld (not checked for the lane's secrets yet)";

export const itemUrl = (workspaceId: string, itemId: string, part = ""): string =>
  `${workspacePath(workspaceId)}/items/${encodeURIComponent(itemId)}${part}`;

export const readItem = (ws: string, id: string) => apiGet<Item>(itemUrl(ws, id));
export const readRuns = async (ws: string, id: string) => (await apiGet<{ items: Run[] }>(itemUrl(ws, id, "/runs"))).items;
export const readRequests = async (ws: string, id: string) => (await apiGet<{ items: ItemRequest[] }>(itemUrl(ws, id, "/requests"))).items;
export const readFindings = (ws: string, id: string) => apiGet<Findings>(itemUrl(ws, id, "/findings"));
export const sendAnswer = (ws: string, id: string, body: AnswerBody) => apiSend<{ id: string }>("POST", itemUrl(ws, id, "/requests"), body);

export interface AnswerBody {
  answer: string;
  reason: string;
  /** The stay whose question it answers: the API refuses it (409) once the item has left it. */
  stay_entered_at?: string;
  outcome?: string;
  scope?: { repositories: unknown; paths: string[] };
  blocked_by?: string[];
}

/** How many lines getItemLog answers at a time, at most. */
const PAGE = 1000;
const LAST = 20;

/** The last lines of a dispatch's log. It is answered from its start, so the end is looked for by
 * jumps that double while there are lines and halve when there are none. */
export async function readLastLines(ws: string, id: string, dispatch: string): Promise<LogLine[]> {
  const read = (after: number) => apiGet<LogPage>(itemUrl(ws, id, `/log?dispatch=${encodeURIComponent(dispatch)}&after=${after}`));
  let page = await read(0);
  for (let jump = PAGE; page.lines.length >= PAGE; ) {
    const far = await read(page.next + jump);
    if (far.lines.length > 0) {
      page = far;
      jump *= 2;
    } else if (jump === 0) break;
    else jump = jump <= PAGE ? 0 : Math.floor(jump / 2);
  }
  if (page.lines.length < LAST && page.lines.length > 0 && page.lines[0].seq > 1) page = await read(Math.max(0, page.next - LAST));
  return page.lines.slice(-LAST);
}
