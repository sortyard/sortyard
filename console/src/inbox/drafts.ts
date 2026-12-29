// What a person typed for an ask and has not sent, kept in this browser so a reload does not lose it.
// It is one person's: the store names whose it is, and signing in as anybody else empties it and
// makes it theirs. Only whose it is now can write to it, so a page of a session before (an answer
// that arrives late, another tab) puts nothing back.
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

function stored(who: string | null): Store | null {
  try {
    const s = JSON.parse(localStorage.getItem(KEY) ?? "null") as Store | null;
    return s && who !== null && s.who === who && typeof s.items === "object" && s.items !== null ? s : null;
  } catch {
    return null;
  }
}

function store(s: Store): void {
  try {
    localStorage.setItem(KEY, JSON.stringify(s));
  } catch {
    // No room, or storage refused: the text stays on the screen, only a reload would lose it.
  }
}

/** Called once a session is known: drafts of anybody else are gone, and the store is this person's. */
export function keepOwnDrafts(session: Session): void {
  const who = whoOf(session);
  if (stored(who) !== null) return;
  localStorage.removeItem(KEY);
  if (who !== null) store({ who, items: {} });
}

export const readDraft = (session: Session, item: string): Draft | null => {
  const items = stored(whoOf(session))?.items;
  return items && Object.hasOwn(items, item) ? items[item] : null;
};

/** Keeps an item's draft, or with null drops it; nothing once the store is somebody else's. */
export function writeDraft(session: Session, item: string, draft: Draft | null): void {
  const own = stored(whoOf(session));
  if (own === null) return;
  const { [item]: _, ...others } = own.items;
  store({ who: own.who, items: draft ? { ...others, [item]: draft } : others });
}
