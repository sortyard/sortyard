// What a person typed for an ask and has not sent, kept in this browser so a reload does not lose it.
// It is one person's: the store names whose it is, and signing in as anybody else empties it.
import type { Session } from "../shell/session";

const KEY = "sortyard.drafts";

export interface Draft {
  /** The stay of the item (its entered_at) the text was typed for. */
  stay: string | null;
  /** The answer whose field was open. */
  answer: string;
  /** What was typed, by answer. */
  texts: Record<string, string>;
}
interface Store {
  who: string;
  items: Record<string, Draft>;
}

/** Who the session is, in its workspace; null when it does not say: then nothing is kept. By the
 * actor the API authenticated, never by `on_behalf_of`: that is a name somebody typed, which two
 * people can share. */
function whoOf(session: Session): string | null {
  const actor = session.actor;
  return actor?.id ? JSON.stringify([session.workspace_id, actor.kind, actor.id]) : null;
}

function stored(who: string | null): Store | null {
  try {
    const s = JSON.parse(localStorage.getItem(KEY) ?? "null") as Store | null;
    return s && who !== null && s.who === who && typeof s.items === "object" && s.items !== null ? s : null;
  } catch {
    return null;
  }
}

/** Called once a session is known: drafts of anybody else are gone. */
export function keepOwnDrafts(session: Session): void {
  if (stored(whoOf(session)) === null) localStorage.removeItem(KEY);
}

export const readDraft = (session: Session, item: string): Draft | null => {
  const items = stored(whoOf(session))?.items;
  return items && Object.hasOwn(items, item) ? items[item] : null;
};

/** Keeps an item's draft, or with null drops it. */
export function writeDraft(session: Session, item: string, draft: Draft | null): void {
  const who = whoOf(session);
  if (who === null) return;
  const { [item]: _, ...others } = stored(who)?.items ?? {};
  try {
    localStorage.setItem(KEY, JSON.stringify({ who, items: draft ? { ...others, [item]: draft } : others } satisfies Store));
  } catch {
    // No room, or storage refused: the text stays on the screen, only a reload would lose it.
  }
}
