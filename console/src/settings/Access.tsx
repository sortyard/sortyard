import { useCallback, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Input } from "../components/ui/input";
import { Select } from "../components/ui/select";
import { ApiError, Unauthorized, type Session } from "../shell/session";
import {
  AGENT_ROLES,
  WORKSPACE_ROLES,
  changeMemberRole,
  issueOperatorToken,
  issueServiceAccountToken,
  listMembers,
  listRoleBindings,
  listTokens,
  removeMember,
  revokeToken,
  type AgentRole,
  type ApiToken,
  type Member,
  type RoleBinding,
  type WorkspaceRole,
} from "./access-api";

// Settings › Access (owner intents I96, I98): the workspace's members and their roles, the role
// bindings with their live tokens, and issuing a break-glass operator or service-account token.
// Hand-built, never an agent-generated view. Every change asks first; an issued token's value is
// shown once, in one dialog, held only in that dialog's state, and gone when it closes. Only an
// admin session gets action controls: an operator or viewer sees the lists alone.

const when = (iso: string) => new Date(iso).toLocaleString();
const reasonOf = (e: unknown) => {
  if (e instanceof ApiError) {
    const text = e.detail ?? `HTTP ${e.status}`;
    return e.reason ? `${text} (${e.reason})` : text;
  }
  return e instanceof Error ? e.message : String(e);
};
const scopeText = (b: RoleBinding) => (b.scope.kind === "project" ? `project ${b.scope.ref}` : "whole workspace");

type Note = { kind: "done" | "refused"; text: string } | null;

function NoteLine({ note }: { note: Note }) {
  if (!note) return null;
  if (note.kind === "done")
    return (
      <Alert role="status">
        <AlertDescription>{note.text}</AlertDescription>
      </Alert>
    );
  return (
    <Alert variant="destructive" role="alert">
      <AlertDescription>{note.text}</AlertDescription>
    </Alert>
  );
}

/** A confirmation: nothing is called until its Yes is pressed; Cancel (or Escape) calls nothing. */
function Confirm({ text, yes, onYes, onCancel }: { text: string; yes: string; onYes: () => void; onCancel: () => void }) {
  const ids = useId();
  const cancelButton = useRef<HTMLButtonElement>(null);
  useEffect(() => cancelButton.current?.focus(), []);
  return (
    <div
      role="alertdialog"
      aria-modal="false"
      aria-labelledby={`${ids}-q`}
      className="flex flex-col gap-2 rounded-md border border-slate-300 p-2 dark:border-slate-600"
      onKeyDown={(e) => {
        if (e.key === "Escape") onCancel();
      }}
    >
      <p id={`${ids}-q`} className="text-sm">
        {text}
      </p>
      <div className="flex gap-2">
        <Button size="sm" variant="destructive" onClick={onYes}>
          {yes}
        </Button>
        <Button ref={cancelButton} size="sm" variant="outline" onClick={onCancel}>
          Cancel
        </Button>
      </div>
    </div>
  );
}

function MemberRow({
  workspaceId,
  member,
  canAct,
  onChanged,
}: {
  workspaceId: string;
  member: Member;
  canAct: boolean;
  onChanged: (note: Note) => void;
}) {
  const ids = useId();
  const id = member.principal_id;
  const [role, setRole] = useState<WorkspaceRole>(member.role);
  const [ask, setAsk] = useState<"none" | "role" | "remove">("none");
  const [busy, setBusy] = useState(false);
  useEffect(() => setRole(member.role), [member.role]);

  async function run(call: () => Promise<unknown>, done: string) {
    setAsk("none");
    setBusy(true);
    try {
      await call();
      onChanged({ kind: "done", text: done });
    } catch (e) {
      if (e instanceof Unauthorized) return;
      setRole(member.role);
      onChanged({ kind: "refused", text: `Refused: ${reasonOf(e)}` });
    } finally {
      setBusy(false);
    }
  }

  return (
    <li aria-label={id} className="flex flex-col gap-2 border-t border-slate-200 py-2 first:border-t-0 dark:border-slate-700">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{id}</span>
        <Badge variant="outline">{member.role}</Badge>
        <span className="text-xs text-slate-500 dark:text-slate-400">
          {member.project_scope ? `project ${member.project_scope}` : "whole workspace"}
        </span>
      </div>
      {canAct && ask === "none" && (
        <div className="flex flex-wrap items-end gap-2">
          <div className="flex flex-col gap-1">
            <label htmlFor={`${ids}-role`} className="text-xs text-slate-600 dark:text-slate-300">
              Role for {id}
            </label>
            <Select id={`${ids}-role`} value={role} disabled={busy} onChange={(e) => setRole(e.target.value as WorkspaceRole)}>
              {WORKSPACE_ROLES.map((r) => (
                <option key={r} value={r}>
                  {r}
                </option>
              ))}
            </Select>
          </div>
          <Button size="sm" variant="outline" disabled={busy || role === member.role} onClick={() => setAsk("role")}>
            Change role of {id}
          </Button>
          <Button size="sm" variant="outline" disabled={busy} onClick={() => setAsk("remove")}>
            Remove {id}
          </Button>
        </div>
      )}
      {canAct && ask === "role" && (
        <Confirm
          text={`Change ${id} from ${member.role} to ${role}?`}
          yes={`Yes, make ${id} ${role}`}
          onYes={() => void run(() => changeMemberRole(workspaceId, id, role), `${id} is now ${role}.`)}
          onCancel={() => {
            setRole(member.role);
            setAsk("none");
          }}
        />
      )}
      {canAct && ask === "remove" && (
        <Confirm
          text={`Remove ${id} from the workspace? Their sessions end at once.`}
          yes={`Yes, remove ${id}`}
          onYes={() => void run(() => removeMember(workspaceId, id), `${id} was removed.`)}
          onCancel={() => setAsk("none")}
        />
      )}
    </li>
  );
}

function TokenRow({
  token,
  canAct,
  onRevoke,
}: {
  token: ApiToken;
  canAct: boolean;
  onRevoke: () => void;
}) {
  const [ask, setAsk] = useState(false);
  const who = token.on_behalf_of?.id ? ` for ${token.on_behalf_of.id}` : "";
  return (
    <li aria-label={`Token ${token.id}`} className="flex flex-col gap-1 py-1 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-xs">{token.id}</span>
        <Badge variant="outline">{token.kind}</Badge>
        <Badge variant="outline">{token.role}</Badge>
        {token.break_glass && <Badge variant="destructive">break-glass</Badge>}
        <span className="text-xs text-slate-500 dark:text-slate-400">
          Issued {when(token.issued_at)}
          {who}, expires {when(token.expires_at)}
        </span>
        {canAct && !ask && (
          <Button size="sm" variant="outline" onClick={() => setAsk(true)}>
            Revoke {token.id}
          </Button>
        )}
      </div>
      {canAct && ask && (
        <Confirm
          text={`Revoke token ${token.id}? Its next request is refused.`}
          yes={`Yes, revoke ${token.id}`}
          onYes={() => {
            setAsk(false);
            onRevoke();
          }}
          onCancel={() => setAsk(false)}
        />
      )}
    </li>
  );
}

/** The one place an issued token's value is shown. It lives in this dialog's state only. */
function ShownOnce({ value, expiresAt, onClose }: { value: string; expiresAt: string; onClose: () => void }) {
  const ids = useId();
  const [copied, setCopied] = useState(false);
  const done = useRef<HTMLButtonElement>(null);
  useEffect(() => done.current?.focus(), []);
  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }
  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby={`${ids}-t`}
      className="flex flex-col gap-2 rounded-md border border-amber-400 p-3"
      onKeyDown={(e) => {
        if (e.key === "Escape") onClose();
      }}
    >
      <p id={`${ids}-t`} className="font-medium">
        New token
      </p>
      <p className="text-sm">Copy it now: it is shown this once and never again. It expires {when(expiresAt)}.</p>
      <Input aria-label="Token value" readOnly value={value} spellCheck={false} className="font-mono" onFocus={(e) => e.target.select()} />
      <div className="flex gap-2">
        <Button size="sm" variant="outline" onClick={() => void copy()}>
          {copied ? "Copied" : "Copy token"}
        </Button>
        <Button ref={done} size="sm" onClick={onClose}>
          Done
        </Button>
      </div>
    </div>
  );
}

function IssueForm({
  workspaceId,
  binding,
  onIssued,
  onNote,
}: {
  workspaceId: string;
  binding: RoleBinding;
  onIssued: () => void;
  onNote: (note: Note) => void;
}) {
  const ids = useId();
  const service = binding.role === "agent-service-account";
  const [open, setOpen] = useState(false);
  const [onBehalf, setOnBehalf] = useState("");
  const [agentRole, setAgentRole] = useState<AgentRole>(AGENT_ROLES[0]);
  const [busy, setBusy] = useState(false);
  const [shown, setShown] = useState<{ value: string; expiresAt: string } | null>(null);

  async function issue(ev: FormEvent) {
    ev.preventDefault();
    if (busy || (!service && !onBehalf.trim())) return;
    setBusy(true);
    try {
      const res = service
        ? await issueServiceAccountToken(workspaceId, binding.id, agentRole)
        : await issueOperatorToken(workspaceId, binding.id, onBehalf.trim());
      setOpen(false);
      setOnBehalf("");
      setShown({ value: res.token, expiresAt: res.expires_at });
    } catch (e) {
      if (!(e instanceof Unauthorized)) onNote({ kind: "refused", text: `Refused: ${reasonOf(e)}` });
    } finally {
      setBusy(false);
    }
  }

  if (shown)
    return (
      <ShownOnce
        value={shown.value}
        expiresAt={shown.expiresAt}
        onClose={() => {
          setShown(null); // the value goes with the dialog
          onIssued();
        }}
      />
    );
  if (!open)
    return (
      <div>
        <Button size="sm" variant="outline" onClick={() => setOpen(true)}>
          Issue token for {binding.principal.id}
        </Button>
      </div>
    );
  return (
    <form onSubmit={issue} className="flex flex-wrap items-end gap-2">
      {service ? (
        <div className="flex flex-col gap-1">
          <label htmlFor={`${ids}-agent`} className="text-xs">
            Agent role
          </label>
          <Select id={`${ids}-agent`} value={agentRole} onChange={(e) => setAgentRole(e.target.value as AgentRole)}>
            {AGENT_ROLES.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </Select>
        </div>
      ) : (
        <div className="flex flex-col gap-1">
          <label htmlFor={`${ids}-who`} className="text-xs">
            On behalf of
          </label>
          <Input id={`${ids}-who`} value={onBehalf} autoComplete="off" onChange={(e) => setOnBehalf(e.target.value)} />
        </div>
      )}
      <Button type="submit" size="sm" disabled={busy || (!service && !onBehalf.trim())}>
        Issue
      </Button>
      <Button type="button" size="sm" variant="outline" onClick={() => setOpen(false)}>
        Cancel
      </Button>
    </form>
  );
}

function BindingCard({
  workspaceId,
  binding,
  canAct,
  onNote,
}: {
  workspaceId: string;
  binding: RoleBinding;
  canAct: boolean;
  onNote: (note: Note) => void;
}) {
  const ids = useId();
  const [tokens, setTokens] = useState<ApiToken[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => {
    try {
      setTokens(await listTokens(workspaceId, binding.id));
      setError(null);
    } catch (e) {
      if (!(e instanceof Unauthorized)) setError(reasonOf(e));
    }
  }, [workspaceId, binding.id]);
  useEffect(() => {
    if (canAct) void load();
  }, [canAct, load]);

  async function revoke(tokenId: string) {
    try {
      await revokeToken(workspaceId, binding.id, tokenId);
      onNote({ kind: "done", text: `Token ${tokenId} was revoked.` });
    } catch (e) {
      if (e instanceof Unauthorized) return;
      onNote({ kind: "refused", text: `Refused: ${reasonOf(e)}` });
    }
    await load();
  }

  let body: ReactNode;
  if (!canAct) body = <p className="text-sm text-slate-500 dark:text-slate-400">Tokens are listed to admins only.</p>;
  else if (error) body = <p className="text-sm text-red-600 dark:text-red-400">Tokens could not be listed: {error}</p>;
  else if (!tokens) body = <p className="text-sm text-slate-500 dark:text-slate-400">Loading…</p>;
  else if (!tokens.length) body = <p className="text-sm text-slate-500 dark:text-slate-400">No live tokens.</p>;
  else
    body = (
      <ul className="flex flex-col">
        {tokens.map((t) => (
          <TokenRow key={t.id} token={t} canAct={canAct} onRevoke={() => void revoke(t.id)} />
        ))}
      </ul>
    );

  return (
    <Card role="region" aria-labelledby={`${ids}-t`}>
      <CardHeader className="flex-row flex-wrap items-center gap-2">
        <CardTitle id={`${ids}-t`}>
          {binding.principal.id} · {binding.role}
        </CardTitle>
        <span className="text-xs text-slate-500 dark:text-slate-400">{scopeText(binding)}</span>
      </CardHeader>
      <CardContent className="flex flex-col gap-2">
        {body}
        {canAct && <IssueForm workspaceId={workspaceId} binding={binding} onIssued={() => void load()} onNote={onNote} />}
      </CardContent>
    </Card>
  );
}

export function Access({ session }: { session: Session }) {
  const workspaceId = session.workspace_id;
  const canAct = session.role === "admin";
  const [members, setMembers] = useState<Member[] | null>(null);
  const [bindings, setBindings] = useState<RoleBinding[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState<Note>(null);
  const [attempt, setAttempt] = useState(0);

  const loadMembers = useCallback(async () => {
    try {
      setMembers(await listMembers(workspaceId));
    } catch (e) {
      if (!(e instanceof Unauthorized)) setError(`Members could not be listed: ${reasonOf(e)}`);
    }
  }, [workspaceId]);

  useEffect(() => {
    setError(null);
    void loadMembers();
    listRoleBindings(workspaceId).then(setBindings, (e) => {
      if (!(e instanceof Unauthorized)) setError(`Role bindings could not be listed: ${reasonOf(e)}`);
    });
  }, [workspaceId, loadMembers, attempt]);

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h2 className="text-lg font-semibold">Access</h2>
        <p className="text-sm text-slate-600 dark:text-slate-300">
          Who is in this workspace, with which role, and the tokens each role binding holds. A token is shown once, when
          it is issued, and never again.
          {!canAct && " Only a workspace admin can change them."}
        </p>
      </div>
      {error && (
        <Alert variant="destructive" className="flex flex-wrap items-center justify-between gap-2">
          <AlertDescription>{error}</AlertDescription>
          <Button variant="outline" size="sm" onClick={() => setAttempt((n) => n + 1)}>
            Retry
          </Button>
        </Alert>
      )}
      <NoteLine note={note} />
      <section aria-label="Members" className="flex flex-col gap-2">
        <h3 className="font-medium">Members</h3>
        {!members ? (
          <p className="text-sm text-slate-500 dark:text-slate-400">Loading…</p>
        ) : !members.length ? (
          <p className="text-sm text-slate-500 dark:text-slate-400">No members.</p>
        ) : (
          <ul className="flex flex-col">
            {members.map((m) => (
              <MemberRow
                key={m.principal_id}
                workspaceId={workspaceId}
                member={m}
                canAct={canAct}
                onChanged={(n) => {
                  setNote(n);
                  void loadMembers();
                }}
              />
            ))}
          </ul>
        )}
      </section>
      <section aria-label="Role bindings" className="flex flex-col gap-2">
        <h3 className="font-medium">Role bindings</h3>
        {!bindings ? (
          <p className="text-sm text-slate-500 dark:text-slate-400">Loading…</p>
        ) : !bindings.length ? (
          <p className="text-sm text-slate-500 dark:text-slate-400">No role bindings.</p>
        ) : (
          <div className="grid gap-3 lg:grid-cols-2">
            {bindings.map((b) => (
              <BindingCard key={b.id} workspaceId={workspaceId} binding={b} canAct={canAct} onNote={setNote} />
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
