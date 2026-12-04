import { useEffect, useId, useRef, useState, useSyncExternalStore, type FormEvent } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Input } from "../components/ui/input";
import type { Session } from "../shell/session";
import {
  credentialState,
  quotaText,
  loadCredentials,
  removeCredential,
  setCredential,
  slugifyCredentialName,
  subscribe,
  who,
  type Credential,
  type CredentialKind,
  type Notice,
} from "./credential-store";

// Settings › API keys: the workspace's model API keys (BYOK; listCredentials, setCredential,
// removeCredential; owner intents I96, I98, I106). Each provider holds any number of named keys.
// Write-only: a key is typed into a password field, sent once and cleared; the page never
// reads, keeps or shows one, and never pre-fills a field. Only a workspace-wide admin writes.

const KINDS: Record<string, string> = { "byok/anthropic": "Anthropic", "byok/openai": "OpenAI" };
const when = (iso: string) => new Date(iso).toLocaleString();

function NoticeLine({ notice }: { notice: Notice }) {
  if (notice.kind === "done")
    return (
      <Alert role="status">
        <AlertDescription>{notice.text}</AlertDescription>
      </Alert>
    );
  return (
    <Alert variant="destructive">
      <AlertDescription>{notice.text}</AlertDescription>
    </Alert>
  );
}

/** A key field: a password input that starts empty and is never filled from anything held. */
function KeyField({ id, label, value, onChange, disabled }: {
  id: string;
  label: string;
  value: string;
  onChange: (v: string) => void;
  disabled: boolean;
}) {
  return (
    <div className="flex flex-col gap-1">
      <label htmlFor={id} className="font-medium text-slate-700 dark:text-slate-200">
        {label}
      </label>
      <Input
        id={id}
        type="password"
        value={value}
        disabled={disabled}
        autoComplete="new-password"
        spellCheck={false}
        onChange={(e) => onChange(e.target.value)}
      />
    </div>
  );
}

function KeyRow({
  workspaceId,
  credential,
  canEdit,
  pending,
}: {
  workspaceId: string;
  credential: Credential;
  canEdit: boolean;
  pending: boolean;
}) {
  const ids = useId();
  const [mode, setMode] = useState<"idle" | "rotate" | "remove">("idle");
  const [value, setValue] = useState("");
  const { kind, name } = credential;
  const [file] = credential.keys;
  // Focus follows the confirmation: onto its safe answer when it opens, and back onto the
  // Remove button when it is answered with Keep it (or Escape).
  const removeButton = useRef<HTMLButtonElement>(null);
  const keepButton = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef(false);
  useEffect(() => {
    if (mode === "remove") keepButton.current?.focus();
    else if (mode === "idle" && returnFocus.current) {
      returnFocus.current = false;
      removeButton.current?.focus();
    }
  }, [mode]);
  const keep = () => {
    returnFocus.current = true;
    setMode("idle");
  };

  function rotate(ev: FormEvent) {
    ev.preventDefault();
    if (!value || pending || !file) return;
    const sent = value;
    setValue(""); // cleared at once: the value lives only in the request
    setMode("idle");
    void setCredential(workspaceId, kind, name, { [file]: sent });
  }

  return (
    <li className="flex flex-col gap-2 border-t border-slate-200 py-3 first:border-t-0 dark:border-slate-700" aria-label={name}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{name}</span>
        <Badge variant="outline">Set</Badge>
        {credential.status && <Badge>{credential.status}</Badge>}
        {quotaText(credential) && <Badge variant="destructive">{quotaText(credential)}</Badge>}
        {credential.updated_at && (
          <span className="text-xs text-slate-500 dark:text-slate-400">
            Updated by {who(credential.updated_by)} at {when(credential.updated_at)}
          </span>
        )}
      </div>
      {canEdit && mode === "idle" && (
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="outline" disabled={pending} onClick={() => setMode("rotate")}>
            Rotate {name}
          </Button>
          <Button ref={removeButton} size="sm" variant="outline" disabled={pending} onClick={() => setMode("remove")}>
            Remove {name}
          </Button>
          {pending && <span className="text-sm text-slate-500 dark:text-slate-400">Saving…</span>}
        </div>
      )}
      {canEdit && mode === "rotate" && (
        <form onSubmit={rotate} className="flex flex-col gap-2 sm:flex-row sm:items-end">
          <KeyField id={`${ids}-rotate`} label={`New key for ${name}`} value={value} onChange={setValue} disabled={pending} />
          <div className="flex gap-2">
            <Button type="submit" size="sm" disabled={!value || pending}>
              Save new key
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={() => {
                setValue("");
                setMode("idle");
              }}
            >
              Cancel
            </Button>
          </div>
        </form>
      )}
      {canEdit && mode === "remove" && (
        <div
          role="alertdialog"
          aria-modal="false"
          aria-labelledby={`${ids}-confirm`}
          className="flex flex-col gap-2"
          onKeyDown={(e) => {
            if (e.key === "Escape") keep();
          }}
        >
          <p id={`${ids}-confirm`} className="text-sm">
            Remove the key {name}? Jobs that use it stop having it; this cannot be undone.
          </p>
          <div className="flex gap-2">
            <Button
              size="sm"
              variant="destructive"
              disabled={pending}
              onClick={() => {
                setMode("idle");
                void removeCredential(workspaceId, kind, name);
              }}
            >
              Yes, remove {name}
            </Button>
            <Button ref={keepButton} size="sm" variant="outline" onClick={keep}>
              Keep it
            </Button>
          </div>
        </div>
      )}
    </li>
  );
}

function KindCard({
  workspaceId,
  kind,
  canEdit,
  pending,
  notice,
}: {
  workspaceId: string;
  kind: CredentialKind;
  canEdit: boolean;
  pending: ReadonlySet<string>;
  notice: Notice | undefined;
}) {
  const ids = useId();
  const title = KINDS[kind.kind] ?? kind.kind;
  const [file] = kind.keys;
  const taken = new Set(kind.credentials.map((c) => c.name));
  const [name, setName] = useState(kind.credentials.length ? "" : "default");
  const [value, setValue] = useState("");
  const slug = slugifyCredentialName(name);
  const nameOk = slug !== "";
  const exists = taken.has(slug);
  // A write for this name still in flight: nothing more is sent for it until it settles.
  const busy = pending.has(`${kind.kind}/${slug}`);

  function add(ev: FormEvent) {
    ev.preventDefault();
    if (!nameOk || exists || busy || !value || !file) return; // the fields keep what was typed
    const sent = value;
    setValue(""); // cleared at once: the value lives only in the request
    setName("");
    void setCredential(workspaceId, kind.kind, slug, { [file]: sent });
  }

  return (
    <Card role="region" aria-labelledby={`${ids}-title`}>
      <CardHeader className="flex-row flex-wrap items-center justify-between gap-2">
        <CardTitle id={`${ids}-title`}>{title}</CardTitle>
        {kind.credentials.length ? (
          <Badge variant="outline">{kind.credentials.length === 1 ? "1 key" : `${kind.credentials.length} keys`}</Badge>
        ) : (
          <Badge>Not set</Badge>
        )}
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        {kind.credentials.length ? (
          <ul className="flex flex-col">
            {kind.credentials.map((c) => (
              <KeyRow
                key={c.name}
                workspaceId={workspaceId}
                credential={c}
                canEdit={canEdit}
                pending={pending.has(`${kind.kind}/${c.name}`)}
              />
            ))}
          </ul>
        ) : (
          <p className="text-sm text-slate-600 dark:text-slate-300">No {title} key is set.</p>
        )}
        {canEdit && (
          <form onSubmit={add} className="flex flex-col gap-2 border-t border-slate-200 pt-3 dark:border-slate-700">
            <div className="grid gap-2 sm:grid-cols-2">
              <div className="flex flex-col gap-1">
                <label htmlFor={`${ids}-name`} className="font-medium text-slate-700 dark:text-slate-200">
                  Name
                </label>
                <Input
                  id={`${ids}-name`}
                  value={name}
                  autoComplete="off"
                  spellCheck={false}
                  aria-invalid={(!!name && !nameOk) || exists || undefined}
                  onChange={(e) => setName(e.target.value)}
                />
              </div>
              <KeyField id={`${ids}-key`} label={`${title} API key`} value={value} onChange={setValue} disabled={false} />
            </div>
            {name && !nameOk && (
              <p className="text-sm text-red-600 dark:text-red-400">That name has no letters or digits — type a name with at least one.</p>
            )}
            {slug !== "" && !exists && slug !== name.trim() && (
              <p className="text-sm text-slate-500 dark:text-slate-400">Will be stored as: {slug}</p>
            )}
            {exists && <p className="text-sm text-red-600 dark:text-red-400">{slug} is set already: use Rotate {slug}.</p>}
            {busy && <p className="text-sm text-slate-500 dark:text-slate-400">{slug} is being saved.</p>}
            <div>
              <Button type="submit" size="sm" disabled={!nameOk || exists || busy || !value}>
                Add {title} key
              </Button>
            </div>
          </form>
        )}
        {notice && <NoticeLine notice={notice} />}
      </CardContent>
    </Card>
  );
}

export function ApiKeys({ session }: { session: Session }) {
  const state = useSyncExternalStore(subscribe, credentialState);
  const [attempt, setAttempt] = useState(0);
  const canEdit = session.role === "admin" && session.project_id === null;

  useEffect(() => {
    void loadCredentials(session.workspace_id);
  }, [session.workspace_id, attempt]);

  const ours = state.workspaceId === session.workspace_id;
  const kinds = ours ? state.kinds?.filter((k) => k.kind in KINDS) : null;
  const error = ours ? state.loadError : null;

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h2 className="text-lg font-semibold">API keys</h2>
        <p className="text-sm text-slate-600 dark:text-slate-300">
          The model API keys worker Jobs use. A key is never shown again once saved.
          {!canEdit &&
            (session.role === "admin"
              ? " This token is confined to a project; keys are workspace-wide, so they are read-only here."
              : " Only a workspace admin can change them.")}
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
      {!kinds && !error && <p className="text-sm text-slate-500 dark:text-slate-400">Loading…</p>}
      {kinds && (
        <div className="grid gap-4 lg:grid-cols-2">
          {kinds.map((k) => (
            <KindCard
              key={k.kind}
              workspaceId={session.workspace_id}
              kind={k}
              canEdit={canEdit}
              pending={state.pending}
              notice={state.notices[k.kind]}
            />
          ))}
        </div>
      )}
    </div>
  );
}
