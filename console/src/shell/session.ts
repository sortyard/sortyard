// The API token lives in sessionStorage only: never a URL, localStorage or a log.
export const TOKEN_KEY = "sortyard.token";
export const PROJECT_KEY = "sortyard.project";
export const THEME_KEY = "sortyard.theme";

export interface Session {
  workspace_id: string;
  role: string;
  project_id: string | null;
  expires_at: string;
}

export interface ItemProject {
  project_id: string;
  counts: Record<string, number>;
}

export const REQUEST_TIMEOUT_MS = 30_000;

export class Unauthorized extends Error {}

// Screens share apiGet; a 401 on any call reaches the app through these listeners.
const unauthorizedListeners = new Set<() => void>();
export function onSessionRejected(fn: () => void): () => void {
  unauthorizedListeners.add(fn);
  return () => {
    unauthorizedListeners.delete(fn);
  };
}

export const getToken = (): string | null => sessionStorage.getItem(TOKEN_KEY);
// Bumped on every sign-in and sign-out, so a response can tell whether it belongs to
// the session it was issued under even when the new session reuses the same token.
let sessionEpoch = 0;
export const getEpoch = (): number => sessionEpoch;
export function setToken(token: string): void {
  sessionEpoch++;
  sessionStorage.setItem(TOKEN_KEY, token);
}
export function clearSession(): void {
  sessionEpoch++;
  sessionStorage.removeItem(TOKEN_KEY);
}

/** GET an API path with the bearer token; a 401 clears the session and throws Unauthorized. */
export async function apiGet<T>(path: string, token: string | null = getToken()): Promise<T> {
  const epoch = sessionEpoch;
  // A request that never answers ends as a network error (unavailable), not a hang.
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), REQUEST_TIMEOUT_MS);
  try {
    const res = await fetch(path, {
      headers: { Authorization: `Bearer ${token ?? ""}`, Accept: "application/json" },
      signal: ctl.signal,
    });
    return await settle<T>(res, epoch, token);
  } finally {
    // The deadline covers the body too: it is cleared only once the body has been read.
    clearTimeout(timer);
  }
}

async function settle<T>(res: Response, epoch: number, token: string | null): Promise<T> {
  if (res.status === 401) {
    // Only clear if no sign-in or sign-out happened since the request was issued: a late
    // 401 from a previous session must not erase a newer one, even with the same token.
    if (sessionEpoch === epoch && getToken() === token) {
      clearSession();
      unauthorizedListeners.forEach((fn) => fn());
    }
    throw new Unauthorized("401");
  }
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as T;
}

export const fetchSession = (token: string): Promise<Session> =>
  apiGet<Session>("/v1/session", token);

export async function fetchProjects(workspaceId: string): Promise<ItemProject[]> {
  const body = await apiGet<{ items: ItemProject[] }>(
    `/v1/workspaces/${encodeURIComponent(workspaceId)}/item-projects`,
  );
  return body.items;
}
