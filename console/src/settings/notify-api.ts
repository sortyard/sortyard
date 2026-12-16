import { apiGet, apiSend } from "../shell/session";

// The calls Settings › Notifications makes (spec/openapi.json, the Notify operations):
// listNotifyChannels, listAddressBindings, startAddressBinding, acceptAddressBinding,
// removeAddressBinding, redeemBindingLink, getNotifyPreferences and setNotifyPreferences.

export type BindingState = "pending" | "proven" | "live" | "failing" | "revoked";

export interface NotifyBinding {
  id: string;
  principal_id: string;
  channel: string;
  address: string | null;
  state: BindingState;
  vendor_name?: string | null;
  acting_identity_id?: string | null;
  started_at: string;
  proven_at?: string | null;
  accepted_at?: string | null;
  revoked_at?: string | null;
  expires_at?: string;
  link?: string;
}

export interface NotifyChannels {
  enabled: string[];
  draining: string[];
  webpush_vapid_public_key?: string | null;
}

export interface NotifyPreferences {
  principal_id: string;
  escalation: string[];
  decision: string[];
}

export const EVENT_KINDS = ["escalation", "decision"] as const;
export type EventKind = (typeof EVENT_KINDS)[number];

const notify = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}/notify`;

export const listNotifyChannels = (workspaceId: string) => apiGet<NotifyChannels>(`${notify(workspaceId)}/channels`);

export const listAddressBindings = (workspaceId: string) =>
  apiGet<{ items: NotifyBinding[] }>(`${notify(workspaceId)}/bindings`).then((r) => r.items);

export const startAddressBinding = (
  workspaceId: string,
  channel: string,
  address?: string,
  material?: Record<string, string>,
) =>
  apiSend<NotifyBinding>("POST", `${notify(workspaceId)}/bindings`, {
    channel,
    ...(address === undefined ? {} : { address }),
    ...(material === undefined ? {} : { material }),
  });

/** Accept a proven binding. A 401 step_up_required here asks for a fresh sign-in; it does not
 * end the session (session.ts keeps it), so the page can offer "Sign in again". */
export const acceptAddressBinding = (workspaceId: string, bindingId: string) =>
  apiSend<NotifyBinding>("POST", `${notify(workspaceId)}/bindings/${encodeURIComponent(bindingId)}/accept`);

export const removeAddressBinding = (workspaceId: string, bindingId: string) =>
  apiSend<void>("DELETE", `${notify(workspaceId)}/bindings/${encodeURIComponent(bindingId)}`);

export const redeemBindingLink = (workspaceId: string, notificationId: string) =>
  apiSend<NotifyBinding>("POST", `${notify(workspaceId)}/links/${encodeURIComponent(notificationId)}/redeem`);

export const getNotifyPreferences = (workspaceId: string, principalId: string) =>
  apiGet<NotifyPreferences>(`${notify(workspaceId)}/preferences/${encodeURIComponent(principalId)}`);

export const setNotifyPreferences = (
  workspaceId: string,
  principalId: string,
  prefs: { escalation: string[]; decision: string[] },
) => apiSend<NotifyPreferences>("PUT", `${notify(workspaceId)}/preferences/${encodeURIComponent(principalId)}`, prefs);

/** Web Push: register the console's service worker, subscribe with the server's VAPID public key,
 * and return the endpoint with its p256dh and auth. */
/** Where the console is served (vite.config.ts `base`), and so where public/notify-sw.js is. */
const CONSOLE_BASE = "/console/";

export async function subscribeWebPush(vapidKey: string): Promise<{ endpoint: string; p256dh: string; auth: string }> {
  // From the console's base (`/console/`), never relative to the page (`/console/settings/` would
  // ask for a path the server answers with the page), scoped to the whole console.
  const base = CONSOLE_BASE;
  const registered = await navigator.serviceWorker.register(`${base}notify-sw.js`, { scope: base });
  // subscribe() needs an active worker; the first registration resolves before it activates.
  const reg = await activeRegistration(registered);
  const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: vapidKey });
  const json = sub.toJSON();
  const p256dh = json.keys?.p256dh;
  const auth = json.keys?.auth;
  if (!json.endpoint || !p256dh || !auth) throw new Error("the browser's subscription has no keys");
  return { endpoint: json.endpoint, p256dh, auth };
}

function activeRegistration(reg: ServiceWorkerRegistration): Promise<ServiceWorkerRegistration> {
  if (reg.active) return Promise.resolve(reg);
  const worker = reg.installing ?? reg.waiting;
  if (!worker) return navigator.serviceWorker.ready;
  return new Promise((resolve, reject) => {
    const onChange = () => {
      if (worker.state === "activated") {
        worker.removeEventListener("statechange", onChange);
        resolve(reg);
      } else if (worker.state === "redundant") {
        worker.removeEventListener("statechange", onChange);
        reject(new Error("the notification service worker did not activate"));
      }
    };
    worker.addEventListener("statechange", onChange);
    onChange();
  });
}
