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
export const setToken = (token: string): void => sessionStorage.setItem(TOKEN_KEY, token);
export function clearSession(): void {
  sessionStorage.removeItem(TOKEN_KEY);
  sessionStorage.removeItem(PROJECT_KEY);
}

/** GET an API path with the bearer token; a 401 clears the session and throws Unauthorized. */
export async function apiGet<T>(path: string, token: string | null = getToken()): Promise<T> {
  const res = await fetch(path, {
    headers: { Authorization: `Bearer ${token ?? ""}`, Accept: "application/json" },
  });
  if (res.status === 401) {
    // Only clear if the rejected token is still the current one: a late 401 from a
    // previous sign-in must not erase a newer session.
    if (getToken() === token) {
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
