// The console's Web Push service worker (SY-DEC-042 Build entry 8). The build emits it as its own
// file at the console root, notify-sw.js, for the settings screen to register.
//
// A push message from the webpush adapter (src/sortyard/notify/adapters/webpush.py) is the JSON
// {text, workspace, actions: [{label, link}]}: the fixed content-free text, the workspace and one
// console link per answer. The worker shows the text with one notification action per entry and
// makes no request; a click on an action opens that action's link. Nothing is answered from
// here: the link opens the console, which answers.

export interface PushAction {
  label: string;
  link: string;
}

export interface PushMessage {
  text: string;
  workspace: string;
  actions: PushAction[];
}

// The parts of the service worker's global scope and events these handlers use (the console's
// TypeScript lib is the DOM's, not WebWorker's).
interface Extendable {
  waitUntil(promise: Promise<unknown>): void;
}

export interface PushEventLike extends Extendable {
  data: { json(): unknown; text(): string } | null;
}

export interface NotificationClickLike extends Extendable {
  action: string;
  notification: { data: unknown; close(): void };
}

export interface ShownOptions {
  tag?: string;
  data: { links: string[] };
  actions: { action: string; title: string }[];
}

export interface WorkerScope {
  // The worker's own location: a relative console link (/notify/<id>?answer=<answer>) is resolved
  // against its origin.
  location: { origin: string };
  registration: { showNotification(title: string, options: ShownOptions): Promise<void> };
  clients: { openWindow(url: string): Promise<unknown> };
  addEventListener(type: "push", listener: (event: PushEventLike) => void): void;
  addEventListener(type: "notificationclick", listener: (event: NotificationClickLike) => void): void;
}

// Shown when a push carries no readable message: still content-free, with no action.
export const FALLBACK_TEXT = "A Sortyard item needs your answer";

/** The absolute http(s) URL of a console link, resolved against the worker's origin (so an
 * origin-relative /notify/<id>?answer=<answer> keeps its path and query), or null for anything
 * else (another scheme, not a string, not a URL). */
export function resolveLink(value: unknown, origin: string): string | null {
  if (typeof value !== "string" || value === "") return null;
  try {
    const url = new URL(value, origin);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
  } catch {
    return null;
  }
}

/** The message a push carries, or null when it is not one: only its text, workspace and the
 * actions with a label and an http(s) link (resolved against `origin`) are kept. */
export function readMessage(event: PushEventLike, origin: string): PushMessage | null {
  let raw: unknown;
  try {
    raw = event.data?.json();
  } catch {
    return null;
  }
  if (!raw || typeof raw !== "object") return null;
  const { text, workspace, actions } = raw as Record<string, unknown>;
  if (typeof text !== "string") return null;
  const kept: PushAction[] = [];
  for (const a of Array.isArray(actions) ? (actions as unknown[]) : []) {
    if (!a || typeof a !== "object") continue;
    const { label, link } = a as Record<string, unknown>;
    const resolved = resolveLink(link, origin);
    if (typeof label === "string" && resolved) kept.push({ label, link: resolved });
  }
  return { text, workspace: typeof workspace === "string" ? workspace : "", actions: kept };
}

// Only the payload's text is shown (CASE 10): the workspace stays in the payload, never on screen.
export function showPush(scope: Pick<WorkerScope, "registration" | "location">, event: PushEventLike): Promise<void> {
  const message = readMessage(event, scope.location.origin) ?? { text: FALLBACK_TEXT, workspace: "", actions: [] };
  return scope.registration.showNotification(message.text, {
    data: { links: message.actions.map((a) => a.link) },
    actions: message.actions.map((a, i) => ({ action: String(i), title: a.label })),
  });
}

/** The link of the clicked action, or null for a click that names no action of the message. */
export function clickedLink(event: NotificationClickLike, origin: string): string | null {
  const links = (event.notification.data as { links?: unknown } | null)?.links;
  if (!Array.isArray(links) || !/^\d+$/.test(event.action)) return null;
  return resolveLink(links[Number(event.action)], origin);
}

export function openClicked(scope: Pick<WorkerScope, "clients" | "location">, event: NotificationClickLike): Promise<unknown> {
  event.notification.close();
  const link = clickedLink(event, scope.location.origin);
  return link ? scope.clients.openWindow(link) : Promise.resolve(null);
}

export function install(scope: WorkerScope): void {
  scope.addEventListener("push", (event) => event.waitUntil(showPush(scope, event)));
  scope.addEventListener("notificationclick", (event) => event.waitUntil(openClicked(scope, event)));
}

// Installed when this runs as a service worker (it has a registration and clients); imported
// anywhere else (the tests), it only exports the handlers.
const scope = globalThis as unknown as Partial<WorkerScope>;
if (scope.registration && scope.clients && scope.location && typeof scope.addEventListener === "function") {
  install(scope as WorkerScope);
}
