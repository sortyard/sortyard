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

function parsed(raw: string | null): Store | null {
  try {
    const s = JSON.parse(raw ?? "null") as Store | null;
    return s && typeof s.who === "string" && typeof s.items === "object" && s.items !== null ? s : null;
  } catch {
    return null;
  }
}
function inStorage(): string | null {
  try {
    return sessionStorage.getItem(KEY);
  } catch {
    return null;
  }
}

// The store as storage did not take it (no room, or refused): until a write goes through it is kept
// here, and only a reload loses it. It counts while storage still holds what it held then: once
// another page of this tab wrote or emptied that, it is out of date.
let unsaved: { over: string | null; store: Store } | null = null;

function stored(): Store | null {
  const raw = inStorage();
  return unsaved?.over === raw ? unsaved.store : parsed(raw);
}
const ofSession = (id: string | null): Store | null => {
  const s = isLive(id) ? stored() : null;
  return s?.id === id ? s : null;
};

/** Writes to the tab's storage; false when it did not take it, and has what it had. */
function saved(s: Store): boolean {
  try {
    sessionStorage.setItem(KEY, JSON.stringify(s));
    unsaved = null;
    return true;
  } catch {
    return false;
  }
}
function store(s: Store): void {
  if (!saved(s)) unsaved = { over: inStorage(), store: s };
}
function empty(): void {
  unsaved = null;
  sessionStorage.removeItem(KEY);
}

/** The version before kept drafts in localStorage, where every tab has them. The same person's are
 * taken into this tab's store, and removed there once that is written: if it is not, they wait for
 * the next start. Anybody else's are removed. */
function takeShared(own: Store | null): void {
  try {
    const shared = parsed(localStorage.getItem(KEY));
    if (own && shared?.who === own.who && !saved({ ...own, items: { ...shared.items, ...own.items } })) return;
    localStorage.removeItem(KEY);
  } catch {
    // Storage refused: there is nothing to take.
  }
}

/** Called once a session is known: the texts of the same person stay, anybody else's are gone. */
export function beginDrafts(session: Session): void {
  const who = whoOf(session);
  const before = stored();
  const id = Array.from(crypto.getRandomValues(new Uint32Array(4)), (n) => n.toString(16)).join("-");
  const own: Store | null = who === null ? null : { id, who, items: before?.who === who ? before.items : {} };
  // The same person's are written over, never removed first: that write may fail.
  if (before?.who !== who) empty();
  if (own) store(own);
  takeShared(own);
  become(id);
}

/** The session is over by a sign-out: nothing typed in it is left. */
export function dropDrafts(): void {
  empty();
  become(null);
}

/** The session expired, or a sign-out waits for its answer: the texts wait in this tab for the same
 * person, and belong to no session until one is known again. */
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

/** Whether a reload would find the item's draft as it is now. */
export function outlastsReload(id: string | null, item: string): boolean {
  const own = ofSession(id);
  const kept = parsed(inStorage());
  return own !== null && kept?.who === own.who && JSON.stringify(kept.items[item]) === JSON.stringify(own.items[item]);
}
