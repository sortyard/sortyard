// What a person typed for an ask and has not sent, kept in this tab so a reload does not lose it.
// The store names whose it is and the one session that may read and write it: a page of a session
// before (an answer that arrives late) names another, or finds none, and puts nothing back.
import type { Session } from "../shell/session";

const KEY = "sortyard.drafts";

export interface Draft {
  /** The stay of the item (its entered_at) the text was typed for. */
  stay: string | null;
  /** The answer whose field was open; "" when none was. */
  answer: string;
  /** What was typed, by answer. */
  texts: Record<string, string>;
  /** What was typed and not sent before, for an earlier stay or beside an answer that was sent: to be copied, never sent. */
  earlier?: string;
}
interface Store {
  /** The session that may use it; null once that ended. */
  id: string | null;
  who: string;
  items: Record<string, Draft>;
}

/** Whose the session is, in its workspace; null when it does not say: then nothing is kept. A
 * signed-in person is the actor the API authenticated. A break-glass session is its token: the
 * tokens of one role binding share their actor, and `on_behalf_of` is a name somebody typed. */
function whoOf(session: Session): string | null {
  const { workspace_id, actor, on_behalf_of, token_id } = session;
  if (on_behalf_of || token_id) return token_id ? JSON.stringify([workspace_id, "token", token_id]) : null;
  return actor?.id ? JSON.stringify([workspace_id, actor.kind, actor.id]) : null;
}

// The session this page is in, while it lives: a random id made when the session is known. It is
// kept in memory, and beside the texts in the store. Null before a session and after its end.
let current: string | null = null;
const listeners = new Set<() => void>();
function become(id: string | null): void {
  current = id;
  listeners.forEach((fn) => fn());
}

/** The id of the session a page begins in; its reads and writes name it. */
export const draftSession = (): string | null => current;
/** Whether that session still lives. After its end a page shows no text of it. */
export const isLive = (id: string | null): boolean => id !== null && id === current;
export function onDraftSession(fn: () => void): () => void {
  listeners.add(fn);
  return () => {
    listeners.delete(fn);
  };
}

function stored(): Store | null {
  try {
    const s = JSON.parse(sessionStorage.getItem(KEY) ?? "null") as Store | null;
    return s && typeof s.who === "string" && typeof s.items === "object" && s.items !== null ? s : null;
  } catch {
    return null;
  }
}
const ofSession = (id: string | null): Store | null => {
  const s = isLive(id) ? stored() : null;
  return s?.id === id ? s : null;
};

function store(s: Store): void {
  try {
    sessionStorage.setItem(KEY, JSON.stringify(s));
  } catch {
    // No room, or storage refused: the text stays on the screen, only a reload would lose it.
  }
}

/** Called as the console starts: drafts were once kept where every tab of the browser has them. */
export function dropSharedDrafts(): void {
  try {
    localStorage.removeItem(KEY);
  } catch {
    // Storage refused: there is nothing in it either.
  }
}

/** Called once a session is known: the texts of the same person stay, anybody else's are gone. */
export function beginDrafts(session: Session): void {
  const who = whoOf(session);
  const before = stored();
  const id = Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16)).join("-");
  sessionStorage.removeItem(KEY);
  if (who !== null) store({ id, who, items: before?.who === who ? before.items : {} });
  become(id);
}

/** The session is over by a sign-out: nothing typed in it is left. */
export function dropDrafts(): void {
  sessionStorage.removeItem(KEY);
  become(null);
}

/** The session is over without one (it expired): the texts wait in this tab for the same person,
 * and belong to no session until they sign in. */
export function suspendDrafts(): void {
  const s = stored();
  if (s) store({ ...s, id: null });
  become(null);
}

/** What the store has for an item; nothing unless it is this session's. */
export const readDraft = (id: string | null, item: string): Draft | null => {
  const items = ofSession(id)?.items;
  return items && Object.hasOwn(items, item) ? items[item] : null;
};

/** Keeps an item's draft, or with null drops it; nothing unless the store is this session's. */
export function writeDraft(id: string | null, item: string, draft: Draft | null): void {
  const own = ofSession(id);
  if (own === null) return;
  const { [item]: _, ...others } = own.items;
  store({ ...own, items: draft ? { ...others, [item]: draft } : others });
}
