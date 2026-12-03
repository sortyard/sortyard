import { ApiError, Unauthorized, apiGet, apiSend } from "../shell/session";

// The provider configuration as the console last knew it, with each stage's pending save and
// its outcome. It lives outside the Settings screen, so a save started there settles here even
// when the person has navigated away, and Settings shows the result when it is opened again.

export interface ProviderEntry {
  stage: string;
  provider: string;
  model: string;
  effort: string | null;
  source: "stored" | "default";
  applied: boolean;
  // Why the stage does not run on this entry (applied false), from the API; null when it does.
  reason?: string | null;
  updated_by: { kind?: string; id?: string } | null;
  updated_at: string | null;
}

export type ProviderValue = Pick<ProviderEntry, "provider" | "model" | "effort">;

export interface Notice {
  // saved: the API's answer; refused: a definite refusal with its reason; unconfirmed: the
  // outcome is unknown and the stage was read again; unread: unknown and the reread failed.
  kind: "saved" | "refused" | "unconfirmed" | "unread";
  text: string;
}

export interface ProviderState {
  workspaceId: string | null;
  entries: ProviderEntry[] | null;
  loadFailed: boolean;
  pending: ReadonlySet<string>;
  notices: Readonly<Record<string, Notice>>;
}

let state: ProviderState = {
  workspaceId: null,
  entries: null,
  loadFailed: false,
  pending: new Set(),
  notices: {},
};
// Bumped whenever a stage's entry is replaced, so an older read cannot overwrite a newer one.
let versions: Record<string, number> = {};
// Bumped on every reset, so a request of a previous workspace or session changes nothing.
let generation = 0;
const listeners = new Set<() => void>();

function set(next: Partial<ProviderState>): void {
  state = { ...state, ...next };
  listeners.forEach((fn) => fn());
}

export const providerState = (): ProviderState => state;
export function subscribe(fn: () => void): () => void {
  listeners.add(fn);
  return () => {
    listeners.delete(fn);
  };
}

const base = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}/provider-config`;
const when = (iso: string) => new Date(iso).toLocaleString();
export const who = (actor: ProviderEntry["updated_by"]) =>
  actor ? [actor.kind, actor.id].filter(Boolean).join(" ") || "unknown" : "unknown";
export const describe = (e: ProviderValue) => `${e.provider} · ${e.model} · effort ${e.effort ?? "provider default"}`;

/** Forget everything (sign-out, another workspace, tests). */
export function resetProviders(workspaceId: string | null = null): void {
  generation++;
  versions = {};
  state = { workspaceId, entries: null, loadFailed: false, pending: new Set(), notices: {} };
  listeners.forEach((fn) => fn());
}

function notice(stage: string, n: Notice | null): void {
  const notices = { ...state.notices };
  if (n) notices[stage] = n;
  else delete notices[stage];
  set({ notices });
}

function settle(stage: string): void {
  const pending = new Set(state.pending);
  pending.delete(stage);
  set({ pending });
}

const same = (a: ProviderEntry, b: ProviderEntry) => JSON.stringify(a) === JSON.stringify(b);

/** Apply a read, keeping any stage replaced since the read began, and keeping the very object
 * of a stage that did not change (so a draft being edited on another card is left alone). */
function applyRead(items: ProviderEntry[], seen: Record<string, number>): void {
  const current = new Map((state.entries ?? []).map((e) => [e.stage, e]));
  const merged = items.map((e) => {
    const had = current.get(e.stage);
    if (had && (versions[e.stage] ?? 0) !== (seen[e.stage] ?? 0)) return had;
    return had && same(had, e) ? had : e;
  });
  set({ entries: merged, loadFailed: false });
}

function replace(entry: ProviderEntry): void {
  versions[entry.stage] = (versions[entry.stage] ?? 0) + 1;
  const entries = (state.entries ?? []).map((e) => (e.stage === entry.stage ? entry : e));
  set({ entries });
}

async function read(workspaceId: string): Promise<ProviderEntry[]> {
  const body = await apiGet<{ items: ProviderEntry[] }>(base(workspaceId));
  return body.items;
}

/** Read the configuration; called when Settings › Providers opens and on Retry. */
export async function loadProviders(workspaceId: string): Promise<void> {
  if (state.workspaceId !== workspaceId) resetProviders(workspaceId);
  const gen = generation;
  const seen = { ...versions };
  set({ loadFailed: false });
  try {
    const items = await read(workspaceId);
    if (gen === generation) applyRead(items, seen);
  } catch (e) {
    // A 401 for the current token already signed out (apiGet).
    if (gen === generation && !(e instanceof Unauthorized)) set({ loadFailed: true });
  }
}

/** After an unknown outcome: read the stage again and show what Sortyard now holds. */
export async function rereadStage(workspaceId: string, stage: string): Promise<void> {
  const gen = generation;
  const seen = { ...versions };
  try {
    const items = await read(workspaceId);
    if (gen !== generation) return;
    applyRead(items, seen);
    const now = state.entries?.find((e) => e.stage === stage);
    notice(stage, {
      kind: "unconfirmed",
      text:
        "The save could not be confirmed. Sortyard now holds " +
        (now ? `${describe(now)}${now.source === "default" ? " (the policy default)" : ""}.` : "no entry for it."),
    });
  } catch (e) {
    if (gen !== generation || e instanceof Unauthorized) return;
    notice(stage, {
      kind: "unread",
      text: "The save could not be confirmed, and what Sortyard now holds could not be read. Reload before saving again.",
    });
  }
}

/** Save one stage. Its fields stay disabled until this settles; the outcome is a notice. */
export async function saveStage(workspaceId: string, stage: string, value: ProviderValue): Promise<void> {
  if (state.pending.has(stage)) return;
  const gen = generation;
  set({ pending: new Set(state.pending).add(stage) });
  notice(stage, null);
  try {
    const after = await apiSend<ProviderEntry>("PUT", `${base(workspaceId)}/${encodeURIComponent(stage)}`, value);
    if (gen !== generation) return;
    replace(after);
    notice(stage, {
      kind: "saved",
      text: `Saved by ${who(after.updated_by)}${after.updated_at ? ` at ${when(after.updated_at)}` : ""}: ${describe(after)}`,
    });
  } catch (e) {
    if (gen !== generation || e instanceof Unauthorized) return;
    if (e instanceof ApiError && e.status >= 400 && e.status < 500) {
      // A definite refusal: the API answered and wrote nothing.
      const reason =
        e.status === 403 ? (e.detail ?? "this token may not change the provider configuration") : (e.detail ?? `HTTP ${e.status}`);
      notice(stage, { kind: "refused", text: `Not saved: ${reason}.` });
    } else {
      // A timeout, a lost connection or a server error: the write may have happened.
      await rereadStage(workspaceId, stage);
    }
  } finally {
    if (gen === generation) settle(stage);
  }
}
