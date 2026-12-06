import { useEffect, useId, useState, useSyncExternalStore, type FormEvent } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Input } from "../components/ui/input";
import { Select } from "../components/ui/select";
import type { Session } from "../shell/session";
import {
  loadProviders,
  providerState,
  rereadStage,
  saveStage,
  subscribe,
  who,
  type Notice,
  type ProviderEntry,
} from "./provider-store";

// Settings › Providers: which provider, model and effort each stage runs on (getProviderConfig,
// updateProviderConfig; owner intent I96). The API lets only a workspace-wide admin change it.
// Saves and their outcomes live in provider-store.ts, outside this screen.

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
const when = (iso: string) => new Date(iso).toLocaleString();

function NoticeLine({ notice }: { notice: Notice }) {
  if (notice.kind === "saved")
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

function StageCard({
  workspaceId,
  entry,
  canEdit,
  pending,
  notice,
}: {
  workspaceId: string;
  entry: ProviderEntry;
  canEdit: boolean;
  pending: boolean;
  notice: Notice | undefined;
}) {
  const ids = useId();
  // The draft starts from the entry, and starts again from it whenever the entry changes (a
  // save settled or the stage was read again); the fields are locked while that can happen.
  const [provider, setProvider] = useState(entry.provider);
  const [model, setModel] = useState(entry.model);
  const [effort, setEffort] = useState(entry.effort ?? "");
  useEffect(() => {
    setProvider(entry.provider);
    setModel(entry.model);
    setEffort(entry.effort ?? "");
  }, [entry]);

  const modelOk = MODEL.test(model);
  const dirty = provider !== entry.provider || model !== entry.model || (effort || null) !== entry.effort;
  // After an unknown outcome whose reread failed, nothing is offered until a reread succeeds.
  const unread = notice?.kind === "unread";
  const locked = !canEdit || pending || unread;
  const title = STAGE_TEXT[entry.stage] ?? entry.stage;

  function save(ev: FormEvent) {
    ev.preventDefault();
    if (locked || !dirty || !modelOk) return;
    void saveStage(workspaceId, entry.stage, { provider, model, effort: effort || null });
  }

  return (
    <Card role="region" aria-labelledby={`${ids}-title`} aria-busy={pending || undefined}>
      <CardHeader className="flex-row flex-wrap items-center justify-between gap-2">
        <CardTitle id={`${ids}-title`}>{title}</CardTitle>
        {entry.source === "default" ? <Badge>Policy default</Badge> : <Badge variant="outline">Set for this workspace</Badge>}
      </CardHeader>
      <CardContent>
        <form onSubmit={save} className="flex flex-col gap-3">
          <div className="grid gap-3 sm:grid-cols-3">
            <div className="flex flex-col gap-1">
              <label htmlFor={`${ids}-provider`} className="font-medium text-slate-700 dark:text-slate-200">
                Provider
              </label>
              <Select id={`${ids}-provider`} value={provider} disabled={locked} onChange={(e) => setProvider(e.target.value)}>
                {PROVIDERS.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </Select>
            </div>
            <div className="flex flex-col gap-1">
              <label htmlFor={`${ids}-model`} className="font-medium text-slate-700 dark:text-slate-200">
                Model
              </label>
              <Input
                id={`${ids}-model`}
                value={model}
                readOnly={locked}
                disabled={locked}
                autoComplete="off"
                spellCheck={false}
                aria-invalid={!modelOk || undefined}
                onChange={(e) => setModel(e.target.value)}
              />
            </div>
            <div className="flex flex-col gap-1">
              <label htmlFor={`${ids}-effort`} className="font-medium text-slate-700 dark:text-slate-200">
                Effort
              </label>
              <Select id={`${ids}-effort`} value={effort} disabled={locked} onChange={(e) => setEffort(e.target.value)}>
                <option value="">provider default</option>
                {EFFORTS.map((x) => (
                  <option key={x} value={x}>
                    {x}
                  </option>
                ))}
              </Select>
            </div>
          </div>
          {!modelOk && <p className="text-red-600 dark:text-red-400">A model is letters, digits and . _ : / - (up to 128).</p>}
          {entry.applied ? (
            <p className="text-xs text-slate-500 dark:text-slate-400">In effect: worker Jobs of this stage run on it.</p>
          ) : (
            <p className="text-xs text-amber-700 dark:text-amber-400">
              Not in effect{entry.reason ? `: ${entry.reason}` : "."}
            </p>
          )}
          {entry.source === "stored" && entry.updated_at && (
            <p className="text-xs text-slate-500 dark:text-slate-400">
              Updated by {who(entry.updated_by)} at {when(entry.updated_at)}
            </p>
          )}
          {canEdit && (
            <div className="flex flex-wrap gap-2">
              <Button type="submit" size="sm" disabled={locked || !dirty || !modelOk}>
                {pending ? "Saving…" : `Save ${title.toLowerCase()}`}
              </Button>
              {unread && (
                <Button variant="outline" size="sm" onClick={() => void rereadStage(workspaceId, entry.stage)}>
                  Reload {title.toLowerCase()}
                </Button>
              )}
            </div>
          )}
          {notice && <NoticeLine notice={notice} />}
        </form>
      </CardContent>
    </Card>
  );
}

export function Providers({ session }: { session: Session }) {
  const state = useSyncExternalStore(subscribe, providerState);
  const [attempt, setAttempt] = useState(0);
  // The API refuses a project-confined token (the configuration is workspace-wide) and every
  // role but admin; the page offers no edit it would refuse.
  const canEdit = session.role === "admin" && session.project_id === null;

  // Read on every opening, so the screen shows what Sortyard holds now; a save still pending
  // or settled since keeps its own result (provider-store.ts).
  useEffect(() => {
    void loadProviders(session.workspace_id);
  }, [session.workspace_id, attempt]);

  const ours = state.workspaceId === session.workspace_id;
  const entries = ours ? state.entries : null;
  const failed = ours && state.loadFailed;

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
      {!entries && !failed && <p className="text-sm text-slate-500 dark:text-slate-400">Loading…</p>}
      {entries && (
        <div className="grid gap-4 lg:grid-cols-2">
          {entries.map((e) => (
            <StageCard
              key={e.stage}
              workspaceId={session.workspace_id}
              entry={e}
              canEdit={canEdit}
              pending={state.pending.has(e.stage)}
              notice={state.notices[e.stage]}
            />
          ))}
        </div>
      )}
    </div>
  );
}
