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
  // Whether Jobs can run on it now: exhausted after a Job on it ran out of quota, until its
  // reset (SY-DEC-031). Absent from an API that predates it.
  capacity?: { state: "ok" | "exhausted"; until: string | null };
  // The slot revision the listed value was written at (R3): a rotation gives it back, and is
  // refused when anything wrote or removed the credential since. Absent from an older API.
  revision?: number | null;
}

/** "out of quota until 3:40 PM" (viewer local time; the date too when it is not today), or
 * null when the credential has quota. */
export function quotaText(c: Pick<Credential, "capacity">, now: Date = new Date()): string | null {
  if (c.capacity?.state !== "exhausted") return null;
  if (!c.capacity.until) return "out of quota";
  return `out of quota until ${untilText(c.capacity.until, now)}`;
}

/** A coming time in the viewer's zone: "3:40 PM", with the date too when it is not today. */
export function untilText(iso: string, now: Date = new Date()): string {
  const until = new Date(iso);
  const time = until.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  const sameDay = until.toDateString() === now.toDateString();
  return sameDay ? time : `${until.toLocaleDateString()} ${time}`;
}

export interface CredentialKind {
  kind: string;
  keys: string[];
  credentials: Credential[];
  // Names removed from this kind (R3: a removal leaves a tombstone at a revision of its own):
  // a new write of one gives that revision, or the API refuses it. Absent from an older API.
  removed?: { name: string; revision: number }[];
}

/** The revision a write of `name` gives (R3): a set credential's, as listed with its value (a
 * rotation), or a removed name's (adding it again); undefined for a name never written. The
 * API stores a typed name as its slug (`slugifyCredentialName`), so it is matched as stored. */
export function heldRevision(kinds: CredentialKind[] | null, kind: string, name: string): number | undefined {
  const entry = (kinds ?? []).find((k) => k.kind === kind);
  if (!entry) return undefined;
  const names = new Set([name, slugifyCredentialName(name)]);
  const listed = entry.credentials.find((c) => names.has(c.name));
  if (listed?.set && typeof listed.revision === "number") return listed.revision;
  const removed = (entry.removed ?? []).find((r) => names.has(r.name));
  return typeof removed?.revision === "number" ? removed.revision : undefined;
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
// Bumped on every reset, so a request of a previous workspace or session changes nothing.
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

/**
 * The stored form of a credential name a person typed — the console mirror of
 * slots.slugify in the API: trimmed and lower-cased, spaces and underscores become
 * dashes, any other character is dropped, dashes are collapsed and trimmed, and the
 * result is cut to 40 characters on a dash boundary where one is in reach. "" when
 * nothing usable remains. A typed name is normalized, never refused for its shape.
 */
export function slugifyCredentialName(typed: string): string {
  if (NAME.test(typed)) return typed; // a stored name, addressed unchanged
  let slug = typed
    .trim()
    .toLowerCase()
    .replace(/[\s_]+/g, "-")
    .replace(/[^a-z0-9-]/g, "")
    .replace(/-{2,}/g, "-")
    .replace(/^-+|-+$/g, "");
  if (slug.length > 40) {
    let cut = slug.slice(0, 40);
    if (slug[40] !== "-" && cut.includes("-")) {
      const head = cut.slice(0, cut.lastIndexOf("-"));
      if (head) cut = head;
    }
    slug = cut.replace(/-+$/, "");
  }
  return slug;
}
const base = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}/credentials`;
const path = (workspaceId: string, kind: string, name: string) =>
  `${base(workspaceId)}/${kind.split("/").map(encodeURIComponent).join("/")}/${encodeURIComponent(name)}`;
export const who = (actor: Credential["updated_by"]) =>
  actor ? [actor.kind, actor.id].filter(Boolean).join(" ") || "unknown" : "unknown";

/** Forget everything (sign-out, another workspace, tests). */
export function resetCredentials(workspaceId: string | null = null): void {
  generation++;
  version = 0;
  reads = 0;
  applied = 0;
  state = { workspaceId, kinds: null, loadError: null, pending: new Set(), notices: {} };
  listeners.forEach((fn) => fn());
}

function notice(key: string, n: Notice | null): void {
  const notices = { ...state.notices };
  if (n) notices[key] = n;
  else delete notices[key];
  set({ notices });
}

// Bumped by every write the API confirmed: a read begun before it holds an older list and is
// dropped. Reads are numbered, so a read that ends late never replaces a later one.
let version = 0;
let reads = 0;
let applied = 0;

/** Read the list; called when Settings › API keys opens, on Retry and after a write. True when
 * the list now shows what this read found (or something newer). */
export async function loadCredentials(workspaceId: string): Promise<boolean> {
  if (state.workspaceId !== workspaceId) resetCredentials(workspaceId);
  const gen = generation;
  const seen = version;
  const seq = ++reads;
  set({ loadError: null });
  try {
    const body = await apiGet<{ kinds: CredentialKind[] }>(base(workspaceId));
    if (gen !== generation) return false;
    if (seen === version && seq > applied) {
      applied = seq;
      set({ kinds: body.kinds, loadError: null });
    }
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

/** Put what the API confirmed into the list at once: the added or rotated entry, or the
 * removal. A read begun before it can no longer replace it. */
function confirmed(kind: string, name: string, entry: Credential | null): void {
  version++;
  const kinds = (state.kinds ?? []).map((k) => {
    if (k.kind !== kind) return k;
    const others = k.credentials.filter((c) => c.name !== name);
    const credentials = entry ? [...others, entry].sort((a, b) => a.name.localeCompare(b.name)) : others;
    return { ...k, credentials };
  });
  set({ kinds });
}

// `key` is the slot (kind/name) a write holds while pending; its outcome is the kind's notice.
async function write(
  workspaceId: string,
  kind: string,
  name: string,
  run: () => Promise<Credential | null>,
  done: string,
  what: string,
): Promise<boolean> {
  const key = `${kind}/${name}`;
  if (state.pending.has(key)) return false;
  const gen = generation;
  set({ pending: new Set(state.pending).add(key) });
  notice(kind, null);
  try {
    const entry = await run();
    if (gen !== generation) return false;
    confirmed(kind, name, entry);
    notice(kind, { kind: "done", text: done });
    await loadCredentials(workspaceId);
    return true;
  } catch (e) {
    if (gen !== generation || e instanceof Unauthorized) return false;
    // A definite refusal: a 4xx, or no credential workspace here (checked before any write).
    if (e instanceof ApiError && ((e.status >= 400 && e.status < 500) || e.reason === "credential_workspace")) {
      notice(kind, { kind: "refused", text: `Not ${what}: ${e.detail ?? `HTTP ${e.status}`}.` });
      return false;
    }
    // A timeout, a lost connection or a server error: the write may have happened.
    const why = e instanceof ApiError && e.detail ? ` (${e.detail})` : "";
    const current = await loadCredentials(workspaceId);
    if (gen !== generation) return false;
    notice(kind, {
      kind: "unconfirmed",
      text: current
        ? `The change could not be confirmed${why}. The list shows what Sortyard holds now.`
        : `The change could not be confirmed${why}, and the list could not be read again: it may be out of date. Retry before changing ${name} again.`,
    });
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
  return write(
    workspaceId,
    kind,
    name,
    () => {
      // A rotation gives the revision of the value it replaces, as listed, and adding a removed
      // name again gives its tombstone's (R3).
      const revision = heldRevision(state.kinds, kind, name);
      return apiSend<Credential>("PUT", path(workspaceId, kind, name), revision === undefined ? { files } : { files, revision });
    },
    `Saved ${name}.`,
    "saved",
  );
}

/** Remove one named credential. */
export function removeCredential(workspaceId: string, kind: string, name: string) {
  return write(
    workspaceId,
    kind,
    name,
    async () => {
      // The removal gives the revision listed with the value it removes (R3): one sent
      // against an old listing never removes a value written since.
      const revision = heldRevision(state.kinds, kind, name);
      const query = revision === undefined ? "" : `?revision=${revision}`;
      await apiSend<undefined>("DELETE", `${path(workspaceId, kind, name)}${query}`);
      return null;
    },
    `Removed ${name}.`,
    "removed",
  );
}
