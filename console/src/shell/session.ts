import { dropDrafts, suspendDrafts } from "../inbox/drafts";
import { consoleSegments, isBindLink } from "../views/runtime";

// A person signed in through the identity provider holds the session as an HttpOnly cookie the
// console never sees (sortyard.api.signin). A break-glass API token lives in sessionStorage only:
// never a URL, localStorage or a log.
export const TOKEN_KEY = "sortyard.token";
// Sent on every request: the API refuses a write authenticated by the session cookie without it
// (a cross-site form cannot set it).
export const CONSOLE_HEADER = "X-Sortyard-Console";
export const PROJECT_KEY = "sortyard.project";
export const THEME_KEY = "sortyard.theme";

export interface Session {
  workspace_id: string;
  role: string;
  actor?: { kind: string; id: string };
  project_id: string | null;
  expires_at: string;
  /** Only on a break-glass token: the person it was issued for. */
  on_behalf_of?: { kind: string; id: string };
  /** Only on a break-glass token: its id, which is no secret. */
  token_id?: string;
}

// The roles the API answers the console's reads for (sortyard.api.permissions: getView, listViews,
// listProjectAsks, getDrain, listSubscriptions, streamEvents and every Settings page's reads). Any
// other role (a filer, a service account) opens only what reads nothing.
const READERS: ReadonlySet<string> = new Set(["admin", "operator", "viewer"]);
export const canRead = (session: Session): boolean => READERS.has(session.role);

export interface ItemProject {
  project_id: string;
  counts: Record<string, number>;
  /** How many open asks it has; absent where that is not said. */
  asks?: number;
}

export const REQUEST_TIMEOUT_MS = 30_000;

export class Unauthorized extends Error {}

/** A non-2xx answer other than 401; `detail` is the problem's detail (RFC 9457) when it sent one,
 * `reason` its reason_code. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly detail: string | null,
    readonly reason: string | null = null,
    /** The problem's other members, as sent. */
    readonly problem: Readonly<Record<string, unknown>> = {},
  ) {
    super(`HTTP ${status}`);
  }
}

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
  suspendDrafts(); // until it is known whose session the token is
  sessionEpoch++;
  sessionStorage.setItem(TOKEN_KEY, token);
}
/** Sign out: what was typed and not sent goes first. */
export function clearSession(): void {
  dropDrafts();
  forgetSession();
}
/** The API ended the session (it expired): the same person finds what they typed in this tab. */
function expireSession(): void {
  suspendDrafts();
  forgetSession();
}
function forgetSession(): void {
  sessionEpoch++;
  sessionStorage.removeItem(TOKEN_KEY);
  sessionPrincipal = null;
}

// Whose cookie session this tab checked (GET /v1/session's actor id), sent in the console
// header: the API refuses a request whose cookie now holds someone else's session (another tab
// signed out and in as another person), and any write before the check ("1").
let sessionPrincipal: string | null = null;
export function setSessionPrincipal(id: string | null): void {
  sessionPrincipal = id;
}
const consoleHeader = (): string => sessionPrincipal ?? "1";

/** GET an API path with the bearer token (or the session cookie when there is none); a 401
 * clears the session and throws Unauthorized. A `probe` (the startup check of the cookie) throws
 * Unauthorized on a 401 but signs nothing out: no session yet is not a session lost. */
export const apiGet = <T>(path: string, token: string | null = getToken(), probe = false): Promise<T> =>
  apiRequest<T>("GET", path, undefined, token, probe);

/** PUT, POST, PATCH or DELETE a JSON body, under the same rules as apiGet. */
export const apiSend = <T>(method: "PUT" | "POST" | "PATCH" | "DELETE", path: string, body?: unknown): Promise<T> =>
  apiRequest<T>(method, path, body, getToken());

async function apiRequest<T>(
  method: string,
  path: string,
  body: unknown,
  token: string | null,
  probe = false,
): Promise<T> {
  const epoch = sessionEpoch;
  // A request that never answers ends as a network error (unavailable), not a hang.
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), REQUEST_TIMEOUT_MS);
  const headers: Record<string, string> = { Accept: "application/json", [CONSOLE_HEADER]: consoleHeader() };
  // No token: the session cookie (same origin) authenticates, sent by the browser itself.
  if (token !== null) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  try {
    const res = await fetch(path, {
      ...(method === "GET" ? {} : { method }),
      headers,
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      signal: ctl.signal,
      credentials: "same-origin",
    });
    return await settle<T>(res, epoch, token, probe);
  } finally {
    // The deadline covers the body too: it is cleared only once the body has been read.
    clearTimeout(timer);
  }
}

async function settle<T>(res: Response, epoch: number, token: string | null, probe = false): Promise<T> {
  if (res.status === 401) {
    if (probe) throw new Unauthorized("401");
    // A 401 step_up_required (acceptAddressBinding) asks for a fresh sign-in for one action: the
    // session itself is still valid, so it is not cleared.
    if (res.headers.get("Content-Type")?.includes("json")) {
      let reason: unknown = null;
      let detail: unknown = null;
      try {
        const problem = (await res.clone().json()) as { reason_code?: unknown; detail?: unknown };
        reason = problem.reason_code;
        detail = problem.detail;
      } catch {
        // Not a problem body: an ordinary 401.
      }
      if (reason === "step_up_required")
        throw new ApiError(401, typeof detail === "string" ? detail : null, "step_up_required");
    }
    // Only clear if no sign-in or sign-out happened since the request was issued: a late
    // 401 from a previous session must not erase a newer one, even with the same token.
    if (sessionEpoch === epoch && getToken() === token) {
      expireSession();
      unauthorizedListeners.forEach((fn) => fn());
    }
    throw new Unauthorized("401");
  }
  if (!res.ok) {
    let detail: string | null = null;
    let reason: string | null = null;
    let members: Record<string, unknown> = {};
    try {
      const problem = (await res.json()) as Record<string, unknown>;
      const text = problem.detail ?? problem.title;
      if (typeof text === "string") detail = text;
      if (typeof problem.reason_code === "string") reason = problem.reason_code;
      members = problem;
    } catch {
      // No JSON problem body: the status alone describes it.
    }
    throw new ApiError(res.status, detail, reason, members);
  }
  // 204 No Content (a DELETE) has no body to read.
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export const fetchSession = (token: string | null, probe = false): Promise<Session> =>
  apiGet<Session>("/v1/session", token, probe);

// How often an open console extends its session (it ends 24 hours after the last time).
export const EXTEND_EVERY_MS = 30 * 60_000;

/** Keep the signed-in person's cookie session alive (the API moves its end and sends the cookie
 * again), and say when it ends now. A failure (null) shows nothing and signs nothing out: the next
 * turn tries again. */
export async function extendCookieSession(): Promise<string | null> {
  try {
    const body = await apiRequest<{ expires_at?: unknown } | undefined>("POST", "/v1/session/extend", undefined, null, true);
    return typeof body?.expires_at === "string" ? body.expires_at : null;
  } catch {
    return null; // Tried again at the next turn.
  }
}

/** Follow the workspace's events (streamEvents) until the stream ends or `signal` aborts it:
 * `onEvent` is called once per event. Rejects when the API does not answer a stream. */
export async function followEvents(workspaceId: string, onEvent: () => void, signal: AbortSignal): Promise<void> {
  const epoch = sessionEpoch;
  const token = getToken();
  const headers: Record<string, string> = { Accept: "text/event-stream", [CONSOLE_HEADER]: consoleHeader() };
  if (token !== null) headers.Authorization = `Bearer ${token}`;
  const res = await fetch(`/v1/workspaces/${encodeURIComponent(workspaceId)}/events/stream`, {
    headers,
    signal,
    credentials: "same-origin",
  });
  if (!res.ok) await settle(res, epoch, token);
  if (!res.body || !res.headers.get("Content-Type")?.startsWith("text/event-stream")) throw new TypeError("not an event stream");
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  // Only that something happened matters here, so a frame is counted by its `data:` line.
  let line = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return;
    const lines = (line + value).split("\n");
    line = lines.pop() ?? "";
    for (const l of lines) if (l.startsWith("data:")) onEvent();
  }
}

/** Whether this installation signs people in through an identity provider, and its name. */
export interface SignInInfo {
  enabled: boolean;
  label: string | null;
}

export async function fetchSignInInfo(): Promise<SignInInfo> {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), REQUEST_TIMEOUT_MS);
  try {
    const res = await fetch("/v1/auth", { headers: { Accept: "application/json" }, signal: ctl.signal });
    if (!res.ok) return { enabled: false, label: null };
    const body = (await res.json()) as Partial<SignInInfo>;
    return { enabled: body.enabled === true, label: typeof body.label === "string" ? body.label : null };
  } catch {
    return { enabled: false, label: null };
  } finally {
    clearTimeout(timer);
  }
}

/** End the identity-provider session (the API revokes it and clears its cookie). True only
 * when the API confirmed it: otherwise the session may still be live, and the console says so. */
export async function endCookieSession(): Promise<boolean> {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), REQUEST_TIMEOUT_MS);
  try {
    const res = await fetch("/v1/auth/sign-out", {
      method: "POST",
      headers: { [CONSOLE_HEADER]: consoleHeader() },
      credentials: "same-origin",
      signal: ctl.signal,
    });
    return res.ok;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

// What the API's sign-in callback reports, as a fixed word (sortyard.api.signin), in words.
const SIGN_IN_ERRORS: Record<string, string> = {
  second_factor_missing:
    "That sign-in did not use a second factor. Turn on 2-Step Verification for your account and sign in again.",
  second_factor_insufficient:
    "That sign-in did not use a second factor. Turn on 2-Step Verification for your account and sign in again.",
  not_a_member: "You signed in, but that account is not a member of this workspace. Ask an owner for an invite.",
  owner_pending: "This workspace is waiting for its owner to sign in with a different account.",
  claim_mismatch: "That claim code was declared for a different account.",
  claim_invalid: "That claim code is not valid here.",
  claim_used: "That claim code has already been used.",
  claim_expired: "That owner claim has expired. Ask the operator to declare the owner again.",
  claim_spent: "That owner claim was tried too many times. Ask the operator to declare the owner again.",
  owner_exists: "This workspace already has an owner. Ask an owner for an invite.",
  expired: "The sign-in took too long. Try again.",
  other_browser: "The sign-in was finished in a different browser than it began in. Try again.",
  unknown_sign_in: "That sign-in was already used or is unknown. Try again.",
  issuer_refused: "The identity provider did not complete the sign-in.",
  issuer_unavailable: "The identity provider could not be reached. Try again.",
  sign_in_off: "Sign-in with an identity provider is not configured on this installation.",
};

export function signInErrorText(code: string): string {
  return SIGN_IN_ERRORS[code] ?? `The sign-in was refused (${code}). Try again.`;
}

/** The sign-in error the callback put in the address, in words (read only; `clearSignInError`
 * removes it, so a reload does not show it again). */
export function readSignInError(): string | null {
  const code = new URL(window.location.href).searchParams.get("sign_in_error");
  if (code === null) return null;
  return signInErrorText(/^[a-z][a-z0-9_]{0,47}$/.test(code) ? code : "refused");
}

export function clearSignInError(): void {
  const url = new URL(window.location.href);
  if (!url.searchParams.has("sign_in_error")) return;
  url.searchParams.delete("sign_in_error");
  window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
}

export async function fetchProjects(workspaceId: string): Promise<ItemProject[]> {
  const body = await apiGet<{ items: ItemProject[] }>(
    `/v1/workspaces/${encodeURIComponent(workspaceId)}/item-projects`,
  );
  return body.items;
}

// Where the person was when they went to the identity provider: its callback always lands on
// /console/, so the address waits here, for one sign-in in this tab.
const PLACE_KEY = "sortyard.place";

/** The query of an address without what the sign-in callback put there. */
function queryOf(url: URL): string {
  if (!url.searchParams.has("sign_in_error")) return url.search;
  const query = new URLSearchParams(url.search);
  query.delete("sign_in_error");
  return query.size ? `?${query}` : "";
}

// The console's root names no page: it is where the callback lands. With a query it is a place.
const atFrontPage = (): boolean =>
  /^\/console\/?$/.test(window.location.pathname) && consoleSegments()?.length === 0 && queryOf(new URL(window.location.href)) === "";

/** An address's path, query and fragment when it may be kept: only under /console/, and never the secret
 * id of a bind link (its fragment, or `notify/<id>`), else null. */
function placeOf(url: URL): string | null {
  if (url.origin !== window.location.origin || !url.pathname.startsWith("/console/")) return null;
  if (isBindLink(url)) return url.pathname;
  // The path is checked too when the fragment is the route: an internal link followed from
  // `notify/<id>` leaves the id in the path.
  for (const segments of [consoleSegments(url), consoleSegments({ pathname: url.pathname, hash: "" })])
    if (segments === null || (segments[0] === "notify" && segments.length > 1)) return null;
  return url.pathname + queryOf(url) + url.hash;
}

/** Called as the identity provider's sign-in form is sent. On the front page an earlier place is
 * kept: a refused sign-in comes back there, and the next try still leads to it. */
export function rememberPlace(): void {
  if (atFrontPage()) return;
  const place = placeOf(new URL(window.location.href));
  if (place === null) sessionStorage.removeItem(PLACE_KEY);
  else sessionStorage.setItem(PLACE_KEY, place);
}

/** After a successful startup check: back to the remembered place, once. An address other than the
 * front page was opened on purpose and stays. */
export function returnToPlace(): void {
  const stored = sessionStorage.getItem(PLACE_KEY);
  sessionStorage.removeItem(PLACE_KEY);
  if (stored === null || !atFrontPage() || !URL.canParse(stored, window.location.origin)) return;
  const place = placeOf(new URL(stored, window.location.origin));
  if (place !== null) window.history.replaceState(null, "", place);
}

// The last page this tab showed, which the not-found page leads back to.
const LAST_KEY = "sortyard.last";

/** Called when a page is shown. An address that may not be kept (placeOf) leaves the last one. */
export function rememberPage(): void {
  const place = placeOf(new URL(window.location.href));
  if (place !== null) sessionStorage.setItem(LAST_KEY, place);
}

export function lastPage(): string | null {
  const stored = sessionStorage.getItem(LAST_KEY);
  return stored !== null && URL.canParse(stored, window.location.origin) ? placeOf(new URL(stored, window.location.origin)) : null;
}

/** Signing out on purpose: the next sign-in opens the front page. */
export function leavePlace(): void {
  sessionStorage.removeItem(PLACE_KEY);
  sessionStorage.removeItem(LAST_KEY);
  if (window.location.pathname.startsWith("/console/")) window.history.replaceState(null, "", "/console/");
}
