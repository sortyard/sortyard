import { apiGet, apiSend } from "../shell/session";
import type { Credential } from "./credential-store";

// The calls Settings › Subscriptions makes (spec/openapi.json): listSubscriptions and
// listCredentials to show each credential, the Codex and Claude sign-in operations, and
// removeCredential. No answer carries a token, and the page sends one value only: the code
// Claude shows after its sign-in, which goes to submitClaudeSignIn and is not kept.

export type Provider = "claude" | "codex";
export type CredentialState = "valid" | "expiring" | "refresh-failed" | "expired" | "unknown";

export interface SubscriptionCredential {
  name: string;
  updated_at: string | null;
  state: CredentialState;
  reason: string | null;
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
}

export interface Actor {
  kind?: string;
  id?: string;
}

export interface Listing {
  items: Subscription[];
  pending: Flow[];
  // Who last wrote each credential, by slot (`byos/<provider>/<name>`), from listCredentials.
  writers: Record<string, Actor | null>;
}

const ws = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}`;
const signIn = (workspaceId: string, provider: Provider) =>
  `${ws(workspaceId)}/credentials/byos/${provider}/sign-in`;

export async function listing(workspaceId: string): Promise<Listing> {
  const subs = await apiGet<{ items: Subscription[]; pending_sign_ins?: Flow[] }>(`${ws(workspaceId)}/subscriptions`);
  const writers: Record<string, Actor | null> = {};
  try {
    const creds = await apiGet<{
      kinds: { kind: string; credentials: { name: string; updated_by: Actor | null }[] }[];
    }>(`${ws(workspaceId)}/credentials`);
    for (const k of creds.kinds) for (const c of k.credentials) writers[`${k.kind}/${c.name}`] = c.updated_by;
  } catch {
    // Who wrote a credential is extra: the states still show without it.
  }
  return { items: subs.items, pending: subs.pending_sign_ins ?? [], writers };
}

export const start = (workspaceId: string, provider: Provider, name: string) =>
  apiSend<Flow>("POST", signIn(workspaceId, provider), { name });

export const poll = (workspaceId: string, flow: Flow) =>
  apiGet<Flow>(`${signIn(workspaceId, flow.provider)}/${encodeURIComponent(flow.flow_id)}`);

export const submitCode = (workspaceId: string, flow: Flow, code: string) =>
  apiSend<Flow>("POST", `${signIn(workspaceId, flow.provider)}/${encodeURIComponent(flow.flow_id)}`, { code });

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
