import { apiGet, apiSend } from "../shell/session";
import type { Credential } from "./credential-store";

// The calls Settings › Subscriptions makes (spec/openapi.json): listSubscriptions, the Codex and
// Claude sign-in operations, and removeCredential. No answer carries a token, and the page sends two values only, to
// submitClaudeSignIn: the code Claude shows after its sign-in, which is not kept, and whose account it is.

export type Provider = "claude" | "codex";
export type CredentialState = "valid" | "expiring" | "refresh-failed" | "expired" | "unknown";

export interface SubscriptionCredential {
  name: string;
  updated_at: string | null;
  state: CredentialState;
  reason: string | null;
  /** Codex: as the issuer says. Claude: as whoever signed in entered it. */
  signed_in_as: string | null;
  last_success: string | null;
  access_expires_at: string | null;
  // Whether Jobs can run on it now (SY-DEC-031); absent from an API that predates it.
  capacity?: Credential["capacity"];
  // The slot revision the listed value was written at (R3): a removal gives it back.
  revision?: number | null;
}

export interface Subscription {
  provider: Provider;
  kind: string;
  credentials: SubscriptionCredential[];
}

export interface Flow {
  flow_id: string;
  provider: Provider;
  name: string;
  state: "pending" | "complete" | "failed" | "expired";
  reason: string | null;
  expires_at: string;
  user_code?: string;
  verification_url?: string;
  interval_seconds?: number;
  authorize_url?: string;
  /** Who started it; only as listed (listSubscriptions). */
  started_by?: Actor;
}

export interface Actor {
  kind?: string;
  id?: string;
}

export interface Listing {
  items: Subscription[];
  /** The sign-ins under way. Null when this person may not sign in: the API lists them only to
   * whoever may (a session's role alone does not tell a member from an owner or admin). */
  pending: Flow[] | null;
}

const ws = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}`;
const signIn = (workspaceId: string, provider: Provider) =>
  `${ws(workspaceId)}/credentials/byos/${provider}/sign-in`;

export async function listing(workspaceId: string): Promise<Listing> {
  const subs = await apiGet<{ items: Subscription[]; pending_sign_ins?: Flow[] }>(`${ws(workspaceId)}/subscriptions`);
  return { items: subs.items, pending: subs.pending_sign_ins ?? null };
}

export const start = (workspaceId: string, provider: Provider, name: string) =>
  apiSend<Flow>("POST", signIn(workspaceId, provider), { name });

export const poll = (workspaceId: string, flow: Pick<Flow, "provider" | "flow_id">) =>
  apiGet<Flow>(`${signIn(workspaceId, flow.provider)}/${encodeURIComponent(flow.flow_id)}`);

export const submitCode = (workspaceId: string, flow: Flow, code: string, account: string) =>
  apiSend<Flow>("POST", `${signIn(workspaceId, flow.provider)}/${encodeURIComponent(flow.flow_id)}`, { code, account });

export const cancel = (workspaceId: string, flow: Flow) =>
  apiSend<Flow>("DELETE", `${signIn(workspaceId, flow.provider)}/${encodeURIComponent(flow.flow_id)}`);

/** Remove a subscription, giving the revision listed with it (R3): a removal sent against an
 * old listing never removes a credential signed in or written since. */
export const remove = (workspaceId: string, provider: Provider, name: string, revision?: number | null) =>
  apiSend<void>(
    "DELETE",
    `${ws(workspaceId)}/credentials/byos/${provider}/${encodeURIComponent(name)}` +
      (typeof revision === "number" ? `?revision=${revision}` : ""),
  );

/** How long to wait between polls; tests shorten it. */
export const timing = { pollMs: (seconds: number | undefined) => Math.max(1, seconds ?? 2) * 1000 };

// The sign-in this tab last followed, by provider: its id only. The list names a sign-in while it
// is pending; one that ended while the page was away (a phone drops a page in the background)
// still answers a poll for an hour, so a page opened again says how it ended.
const followKey = (workspaceId: string, provider: Provider) => `sortyard.sign-in.${workspaceId}.${provider}`;
export const followed = (workspaceId: string, provider: Provider): string | null =>
  sessionStorage.getItem(followKey(workspaceId, provider));
export const keepFollowed = (workspaceId: string, flow: Pick<Flow, "provider" | "flow_id">): void =>
  sessionStorage.setItem(followKey(workspaceId, flow.provider), flow.flow_id);
/** Forgets this sign-in; one followed since stays. */
export const forgetFollowed = (workspaceId: string, flow: Pick<Flow, "provider" | "flow_id">): void => {
  if (followed(workspaceId, flow.provider) === flow.flow_id) sessionStorage.removeItem(followKey(workspaceId, flow.provider));
};
