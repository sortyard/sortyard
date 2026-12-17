import { apiGet, apiSend } from "../shell/session";

// The calls Settings › Access makes (spec/openapi.json): listMembers, changeMemberRole,
// removeMember, listRoleBindings, listRoleBindingTokens, revokeToken, issueOperatorToken and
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

export async function listRoleBindings(workspaceId: string): Promise<RoleBinding[]> {
  const out: RoleBinding[] = [];
  let cursor: string | null = null;
  // Every page: the bindings are few, and a page left unread would hide its tokens.
  for (let page = 0; page < 50; page++) {
    const q: string = cursor ? `?cursor=${encodeURIComponent(cursor)}` : "";
    const res: { items: RoleBinding[]; next_cursor?: string | null } = await apiGet(
      `${ws(workspaceId)}/role-bindings${q}`,
    );
    out.push(...res.items);
    cursor = res.next_cursor ?? null;
    if (!cursor) break;
  }
  return out;
}

export const listTokens = async (workspaceId: string, bindingId: string) =>
  (await apiGet<{ items: ApiToken[] }>(`${binding(workspaceId, bindingId)}/tokens`)).items;

export const revokeToken = (workspaceId: string, bindingId: string, tokenId: string) =>
  apiSend<ApiToken>("DELETE", `${binding(workspaceId, bindingId)}/tokens/${encodeURIComponent(tokenId)}`);

export const issueOperatorToken = (workspaceId: string, bindingId: string, onBehalfOf: string) =>
  apiSend<Issued>("POST", `${binding(workspaceId, bindingId)}/operator-tokens`, { on_behalf_of: onBehalfOf });

export const issueServiceAccountToken = (workspaceId: string, bindingId: string, agentRole: AgentRole) =>
  apiSend<Issued>("POST", `${binding(workspaceId, bindingId)}/tokens`, { agent_role: agentRole });
