import { apiGet, apiSend } from "../shell/session";

// The calls Settings › Access makes (spec/openapi.json): listMembers, changeMemberRole,
// removeMember, listRoleBindings, listRoleBindingTokens (any person role, read only), revokeToken, issueOperatorToken and
// issueServiceAccountToken. Only the two issue operations answer a token value, once; the page
// shows it in one dialog and keeps it nowhere else.

export type WorkspaceRole = "owner" | "admin" | "member" | "viewer";
export const WORKSPACE_ROLES: WorkspaceRole[] = ["owner", "admin", "member", "viewer"];
export const AGENT_ROLES = ["conductor", "build-worker", "sensor", "grooming-agent", "notifier"] as const;
export type AgentRole = (typeof AGENT_ROLES)[number];

export interface Member {
  workspace_id: string;
  principal_id: string;
  role: WorkspaceRole;
  project_scope: string | null;
}

export interface RoleBinding {
  id: string;
  principal: { kind: string; id: string };
  role: "admin" | "operator" | "viewer" | "filer" | "agent-service-account";
  scope: { kind: "workspace" | "project"; ref?: string };
}

export interface ApiToken {
  id: string;
  kind: "service-account" | "operator";
  role: string;
  issued_at: string;
  expires_at: string;
  revoked_at?: string | null;
  break_glass: boolean;
  on_behalf_of: { kind?: string; id?: string } | null;
  project_id?: string | null;
  stage_run_id?: string | null;
}

/** An issue's answer: the value, shown once. */
export interface Issued {
  token: string;
  expires_at: string;
}

const ws = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}`;
const binding = (workspaceId: string, id: string) => `${ws(workspaceId)}/role-bindings/${encodeURIComponent(id)}`;

export const listMembers = async (workspaceId: string) =>
  (await apiGet<{ items: Member[] }>(`${ws(workspaceId)}/members`)).items;

export const changeMemberRole = (workspaceId: string, principalId: string, role: WorkspaceRole) =>
  apiSend<Member>("PATCH", `${ws(workspaceId)}/members/${encodeURIComponent(principalId)}`, { role });

export const removeMember = (workspaceId: string, principalId: string) =>
  apiSend<void>("DELETE", `${ws(workspaceId)}/members/${encodeURIComponent(principalId)}`);

/** Every binding, following each cursor the server answers to its end: a page left unread
 * would hide its bindings and their tokens. A cursor answered twice (a server that would loop
 * forever) is an error, never a silently shortened list. */
export async function listRoleBindings(workspaceId: string): Promise<RoleBinding[]> {
  const out: RoleBinding[] = [];
  const seen = new Set<string>();
  let cursor: string | null = null;
  for (;;) {
    const q: string = cursor ? `?cursor=${encodeURIComponent(cursor)}` : "";
    const res: { items: RoleBinding[]; next_cursor?: string | null } = await apiGet(
      `${ws(workspaceId)}/role-bindings${q}`,
    );
    out.push(...res.items);
    cursor = res.next_cursor ?? null;
    if (!cursor) return out;
    if (seen.has(cursor)) throw new Error("the role bindings' pages repeat a cursor; the list is incomplete");
    seen.add(cursor);
  }
}

export const listTokens = async (workspaceId: string, bindingId: string) =>
  (await apiGet<{ items: ApiToken[] }>(`${binding(workspaceId, bindingId)}/tokens`)).items;

export const revokeToken = (workspaceId: string, bindingId: string, tokenId: string) =>
  apiSend<ApiToken>("DELETE", `${binding(workspaceId, bindingId)}/tokens/${encodeURIComponent(tokenId)}`);

export const issueOperatorToken = (workspaceId: string, bindingId: string, onBehalfOf: string) =>
  apiSend<Issued>("POST", `${binding(workspaceId, bindingId)}/operator-tokens`, { on_behalf_of: onBehalfOf });

/** What a service-account token is confined to (auth.issue_service_account_token): a sensor or
 * grooming token to a project (required for a sensor unless the binding names one), a
 * build-worker token to one stage run (and never a project). */
export interface ServiceAccountIssue {
  agent_role: AgentRole;
  project_id?: string;
  stage_run_id?: string;
}

export const issueServiceAccountToken = (workspaceId: string, bindingId: string, request: ServiceAccountIssue) =>
  apiSend<Issued>("POST", `${binding(workspaceId, bindingId)}/tokens`, request);
