import { useEffect, useId, useState, type FormEvent } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Input } from "../components/ui/input";
import { Select } from "../components/ui/select";
import { ApiError, Unauthorized, apiGet, apiSend, type Session } from "../shell/session";

// Settings › Providers: which provider, model and effort each stage runs on (getProviderConfig,
// updateProviderConfig; owner intent I96). The API lets only a workspace-wide admin change it.

export interface ProviderEntry {
  stage: string;
  provider: string;
  model: string;
  effort: string | null;
  source: "stored" | "default";
  applied: boolean;
  updated_by: { kind?: string; id?: string } | null;
  updated_at: string | null;
}

const PROVIDERS = ["claude", "codex"];
const EFFORTS = ["low", "medium", "high"];
// The API's rule for a model name (handlers.py _MODEL).
const MODEL = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$/;
const STAGE_TEXT: Record<string, string> = {
  build: "Build",
  fix: "Fix",
  review: "Review",
  view: "View",
};

const base = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}/provider-config`;
const when = (iso: string) => new Date(iso).toLocaleString();
const who = (actor: ProviderEntry["updated_by"]) =>
  actor ? [actor.kind, actor.id].filter(Boolean).join(" ") || "unknown" : "unknown";
const describe = (e: Pick<ProviderEntry, "provider" | "model" | "effort">) =>
  `${e.provider} · ${e.model} · effort ${e.effort ?? "provider default"}`;

function failure(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.status === 403) return `Refused: ${e.detail ?? "this token may not change the provider configuration"}.`;
    return `Not saved (${e.status})${e.detail ? `: ${e.detail}` : "."}`;
  }
  return "Not saved: Sortyard is unavailable. Try again.";
}

function StageCard({
  workspaceId,
  entry,
  canEdit,
  onSaved,
}: {
  workspaceId: string;
  entry: ProviderEntry;
  canEdit: boolean;
  onSaved: (e: ProviderEntry) => void;
}) {
  const ids = useId();
  const [provider, setProvider] = useState(entry.provider);
  const [model, setModel] = useState(entry.model);
  const [effort, setEffort] = useState(entry.effort ?? "");
  const [busy, setBusy] = useState(false);
  const [audit, setAudit] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const modelOk = MODEL.test(model);
  const dirty = provider !== entry.provider || model !== entry.model || (effort || null) !== entry.effort;
  const title = STAGE_TEXT[entry.stage] ?? entry.stage;

  async function save(ev: FormEvent) {
    ev.preventDefault();
    if (!canEdit || !dirty || !modelOk || busy) return;
    setBusy(true);
    setError(null);
    setAudit(null);
    try {
      const after = await apiSend<ProviderEntry>("PUT", `${base(workspaceId)}/${encodeURIComponent(entry.stage)}`, {
        provider,
        model,
        effort: effort || null,
      });
      onSaved(after);
      setProvider(after.provider);
      setModel(after.model);
      setEffort(after.effort ?? "");
      // The audit entry the API recorded: who, when, what it replaced and with what.
      setAudit(
        `Saved by ${who(after.updated_by)}${after.updated_at ? ` at ${when(after.updated_at)}` : ""}: ` +
          `${describe(entry)} → ${describe(after)}`,
      );
    } catch (e) {
      // A 401 for the current token already signed out (apiSend).
      if (!(e instanceof Unauthorized)) setError(failure(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card role="region" aria-labelledby={`${ids}-title`}>
      <CardHeader className="flex-row flex-wrap items-center justify-between gap-2">
        <CardTitle id={`${ids}-title`}>{title}</CardTitle>
        {entry.source === "default" ? <Badge>Policy default</Badge> : <Badge variant="outline">Set for this workspace</Badge>}
      </CardHeader>
      <CardContent>
        <form onSubmit={save} className="flex flex-col gap-3">
          <div className="grid gap-3 sm:grid-cols-3">
            <div className="flex flex-col gap-1">
              <label htmlFor={`${ids}-provider`} className="font-medium text-slate-700">
                Provider
              </label>
              <Select
                id={`${ids}-provider`}
                value={provider}
                disabled={!canEdit}
                onChange={(e) => setProvider(e.target.value)}
              >
                {PROVIDERS.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </Select>
            </div>
            <div className="flex flex-col gap-1">
              <label htmlFor={`${ids}-model`} className="font-medium text-slate-700">
                Model
              </label>
              <Input
                id={`${ids}-model`}
                value={model}
                readOnly={!canEdit}
                disabled={!canEdit}
                autoComplete="off"
                spellCheck={false}
                aria-invalid={!modelOk || undefined}
                onChange={(e) => setModel(e.target.value)}
              />
            </div>
            <div className="flex flex-col gap-1">
              <label htmlFor={`${ids}-effort`} className="font-medium text-slate-700">
                Effort
              </label>
              <Select id={`${ids}-effort`} value={effort} disabled={!canEdit} onChange={(e) => setEffort(e.target.value)}>
                <option value="">provider default</option>
                {EFFORTS.map((x) => (
                  <option key={x} value={x}>
                    {x}
                  </option>
                ))}
              </Select>
            </div>
          </div>
          {!modelOk && <p className="text-red-600">A model is letters, digits and . _ : / - (up to 128).</p>}
          {entry.source === "stored" && entry.updated_at && (
            <p className="text-xs text-slate-500">
              Updated by {who(entry.updated_by)} at {when(entry.updated_at)}
            </p>
          )}
          {canEdit && (
            <div>
              <Button type="submit" size="sm" disabled={!dirty || !modelOk || busy}>
                {busy ? "Saving…" : `Save ${title.toLowerCase()}`}
              </Button>
            </div>
          )}
          {audit && (
            <Alert role="status">
              <AlertDescription>{audit}</AlertDescription>
            </Alert>
          )}
          {error && (
            <Alert variant="destructive">
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}
        </form>
      </CardContent>
    </Card>
  );
}

export function Providers({ session }: { session: Session }) {
  const [entries, setEntries] = useState<ProviderEntry[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  // The API refuses a project-confined token (the configuration is workspace-wide) and every
  // role but admin; the page offers no edit it would refuse.
  const canEdit = session.role === "admin" && session.project_id === null;

  useEffect(() => {
    let live = true;
    setFailed(false);
    apiGet<{ items: ProviderEntry[] }>(base(session.workspace_id)).then(
      (body) => {
        if (live) setEntries(body.items);
      },
      (e) => {
        if (live && !(e instanceof Unauthorized)) setFailed(true);
      },
    );
    return () => {
      live = false;
    };
  }, [session.workspace_id, attempt]);

  const saved = (after: ProviderEntry) =>
    setEntries((cur) => cur?.map((e) => (e.stage === after.stage ? after : e)) ?? cur);

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h2 className="text-lg font-semibold">Providers</h2>
        <p className="text-sm text-slate-600 dark:text-slate-300">
          The provider, model and effort each kind of work runs on.
          {!canEdit &&
            (session.role === "admin"
              ? " This token is confined to a project; the configuration is workspace-wide, so it is read-only here."
              : " Only a workspace admin can change it.")}
        </p>
      </div>
      {failed && (
        <Alert variant="destructive" className="flex flex-wrap items-center justify-between gap-2">
          <AlertDescription>Sortyard is unavailable: the provider configuration did not load.</AlertDescription>
          <Button variant="outline" size="sm" onClick={() => setAttempt((n) => n + 1)}>
            Retry
          </Button>
        </Alert>
      )}
      {!entries && !failed && <p className="text-sm text-slate-500">Loading…</p>}
      {entries?.some((e) => !e.applied) && (
        <Alert>
          <AlertDescription>
            Stored only: worker Jobs do not run on this configuration yet. It takes effect when they start reading it.
          </AlertDescription>
        </Alert>
      )}
      {entries && (
        <div className="grid gap-4 lg:grid-cols-2">
          {entries.map((e) => (
            <StageCard
              key={e.stage}
              workspaceId={session.workspace_id}
              entry={e}
              canEdit={canEdit}
              onSaved={saved}
            />
          ))}
        </div>
      )}
    </div>
  );
}
