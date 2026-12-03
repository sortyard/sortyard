import { ApiError, Unauthorized, apiGet, apiSend } from "../shell/session";

// The workspace's credentials as the console last knew them (listCredentials), and each
// pending write with its outcome. Write-only: a value goes out once in a setCredential body and
// is never read back, kept or shown (the API never answers one).

export interface Credential {
  kind: string;
  name: string;
  set: boolean;
  keys: string[];
  updated_at: string | null;
  updated_by: { kind?: string; id?: string } | null;
  status: string | null;
}

export interface CredentialKind {
  kind: string;
  keys: string[];
  credentials: Credential[];
}

export interface Notice {
  // done: the API's answer; refused: a definite refusal; unconfirmed: unknown, read again.
  kind: "done" | "refused" | "unconfirmed";
  text: string;
}

export interface CredentialState {
  workspaceId: string | null;
  kinds: CredentialKind[] | null;
  // Why the list did not load: unavailable (retry), or the API's reason (e.g. no credential
  // workspace is configured, or this is not it).
  loadError: string | null;
  pending: ReadonlySet<string>;
  // The last outcome of a write, by kind.
  notices: Readonly<Record<string, Notice>>;
}

let state: CredentialState = { workspaceId: null, kinds: null, loadError: null, pending: new Set(), notices: {} };
let generation = 0;
const listeners = new Set<() => void>();

function set(next: Partial<CredentialState>): void {
  state = { ...state, ...next };
  listeners.forEach((fn) => fn());
}

export const credentialState = (): CredentialState => state;
export function subscribe(fn: () => void): () => void {
  listeners.add(fn);
  return () => {
    listeners.delete(fn);
  };
}

export const NAME = /^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$/;
const base = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}/credentials`;
const path = (workspaceId: string, kind: string, name: string) =>
  `${base(workspaceId)}/${kind.split("/").map(encodeURIComponent).join("/")}/${encodeURIComponent(name)}`;
export const who = (actor: Credential["updated_by"]) =>
  actor ? [actor.kind, actor.id].filter(Boolean).join(" ") || "unknown" : "unknown";

/** Forget everything (sign-out, another workspace, tests). */
export function resetCredentials(workspaceId: string | null = null): void {
  generation++;
  state = { workspaceId, kinds: null, loadError: null, pending: new Set(), notices: {} };
  listeners.forEach((fn) => fn());
}

function notice(key: string, n: Notice | null): void {
  const notices = { ...state.notices };
  if (n) notices[key] = n;
  else delete notices[key];
  set({ notices });
}

/** Read the list; called when Settings › API keys opens, on Retry and after an unknown outcome. */
export async function loadCredentials(workspaceId: string): Promise<boolean> {
  if (state.workspaceId !== workspaceId) resetCredentials(workspaceId);
  const gen = generation;
  set({ loadError: null });
  try {
    const body = await apiGet<{ kinds: CredentialKind[] }>(base(workspaceId));
    if (gen === generation) set({ kinds: body.kinds, loadError: null });
    return true;
  } catch (e) {
    if (gen !== generation || e instanceof Unauthorized) return false;
    const reason =
      e instanceof ApiError && (e.status === 404 || e.status === 503) && e.detail
        ? e.detail
        : "Sortyard is unavailable: the credentials did not load.";
    set({ loadError: reason });
    return false;
  }
}

// `key` is the slot (kind/name) a write holds while pending; its outcome is the kind's notice.
async function write(
  workspaceId: string,
  key: string,
  run: () => Promise<unknown>,
  done: string,
  what: string,
): Promise<boolean> {
  if (state.pending.has(key)) return false;
  const gen = generation;
  const kind = key.slice(0, key.lastIndexOf("/"));
  set({ pending: new Set(state.pending).add(key) });
  notice(kind, null);
  try {
    await run();
    if (gen !== generation) return false;
    notice(kind, { kind: "done", text: done });
    await loadCredentials(workspaceId);
    return true;
  } catch (e) {
    if (gen !== generation || e instanceof Unauthorized) return false;
    if (e instanceof ApiError && e.status >= 400 && e.status < 500) {
      notice(kind, { kind: "refused", text: `Not ${what}: ${e.detail ?? `HTTP ${e.status}`}.` });
    } else {
      // A timeout, a lost connection or a server error: the write may have happened.
      await loadCredentials(workspaceId);
      notice(kind, {
        kind: "unconfirmed",
        text: `The change could not be confirmed. The list shows what Sortyard holds now.`,
      });
    }
    return false;
  } finally {
    if (gen === generation) {
      const pending = new Set(state.pending);
      pending.delete(key);
      set({ pending });
    }
  }
}

/** Add a name or rotate one: the value is sent once and not kept. True when the API took it. */
export function setCredential(workspaceId: string, kind: string, name: string, files: Record<string, string>) {
  const key = `${kind}/${name}`;
  return write(
    workspaceId,
    key,
    () => apiSend("PUT", path(workspaceId, kind, name), { files }),
    `Saved ${name}.`,
    "saved",
  );
}

/** Remove one named credential. */
export function removeCredential(workspaceId: string, kind: string, name: string) {
  const key = `${kind}/${name}`;
  return write(workspaceId, key, () => apiSend("DELETE", path(workspaceId, kind, name)), `Removed ${name}.`, "removed");
}
