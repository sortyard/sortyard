import { useCallback, useEffect, useId, useState } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Select } from "../components/ui/select";
import { ApiError, Unauthorized, apiGet, apiSend, fetchProjects, type Session } from "../shell/session";

// Settings › Workflows: a project's (or the workspace's) item state table and decision policy,
// where each comes from, its version history, and an editor that checks before it saves
// (SY-DEC-040, sy-console-definitions). Every action is one of the definition registry's API
// operations: getEffectiveDefinition, listDefinitionVersions, getDefinitionVersion,
// checkDefinition and adoptDefinitionVersion. Plain on purpose: the visual redesign comes later.

export interface Definition {
  kind: string;
  scope: "project" | "workspace" | "default";
  project_id: string | null;
  version: number | null;
  text: string;
  adopted_by: { kind?: string; id?: string } | null;
  adopted_at: string | null;
  reason: string | null;
}

const KINDS = [
  { id: "state-table", label: "State table" },
  { id: "decision-policy", label: "Decision policy" },
] as const;
type Kind = (typeof KINDS)[number]["id"];

const WORKSPACE = "";
const who = (actor: Definition["adopted_by"]) =>
  actor ? [actor.kind, actor.id].filter(Boolean).join(" ") || "unknown" : "unknown";
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString() : "");

function base(workspaceId: string, kind: Kind): string {
  return `/v1/workspaces/${encodeURIComponent(workspaceId)}/definitions/${kind}`;
}
const scopeQuery = (project: string) => (project ? `?project_id=${encodeURIComponent(project)}` : "");

/** Where a definition comes from, in words. */
export function source(d: Definition, project: string): string {
  if (d.scope === "default")
    return project
      ? "Nothing is adopted for this project or the workspace: it runs on the default Sortyard ships."
      : "Nothing is adopted for the workspace: it runs on the default Sortyard ships.";
  const scope = d.scope === "project" ? `project ${d.project_id}` : "the workspace";
  return `Version ${d.version} of ${scope}, adopted by ${who(d.adopted_by)} at ${when(d.adopted_at)}.`;
}

function failure(e: unknown): string {
  if (e instanceof ApiError) return e.detail ?? `Sortyard answered ${e.status}.`;
  return "Sortyard is unavailable: try again.";
}

export function Workflows({ session }: { session: Session }) {
  const ids = useId();
  // A project-confined token reaches its own project only; the API decides what it may write.
  const confined = session.project_id;
  const canEdit = session.role === "admin" || session.role === "operator";
  const [projects, setProjects] = useState<string[]>(confined ? [confined] : []);
  const [project, setProject] = useState<string>(confined ?? WORKSPACE);
  const [kind, setKind] = useState<Kind>("state-table");
  const [effective, setEffective] = useState<Definition | null>(null);
  const [history, setHistory] = useState<Definition[]>([]);
  const [draft, setDraft] = useState("");
  const [reason, setReason] = useState("");
  const [errors, setErrors] = useState<string[] | null>(null);
  const [checked, setChecked] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (confined) return;
    let live = true;
    fetchProjects(session.workspace_id).then(
      (p) => live && setProjects(p.map((x) => x.project_id)),
      () => undefined, // the workspace scope stays: the list only offers projects
    );
    return () => {
      live = false;
    };
  }, [session.workspace_id, confined]);

  const load = useCallback(async () => {
    const path = base(session.workspace_id, kind);
    const [now, versions] = await Promise.all([
      apiGet<Definition>(path + scopeQuery(project)),
      apiGet<{ items: Definition[] }>(`${path}/versions${scopeQuery(project)}`),
    ]);
    return { now, versions: versions.items };
  }, [session.workspace_id, kind, project]);

  useEffect(() => {
    let live = true;
    setEffective(null);
    setLoadFailed(false);
    setErrors(null);
    setChecked(null);
    load().then(
      ({ now, versions }) => {
        if (!live) return;
        setEffective(now);
        setHistory(versions);
        setDraft(now.text);
      },
      (e) => live && !(e instanceof Unauthorized) && setLoadFailed(true),
    );
    return () => {
      live = false;
    };
  }, [load, attempt]);

  async function check(): Promise<string[] | null> {
    setBusy(true);
    setNotice(null);
    try {
      const r = await apiSend<{ ok: boolean; errors: string[] }>("POST", `${base(session.workspace_id, kind)}/check`, {
        text: draft,
      });
      setErrors(r.errors);
      setChecked(draft);
      return r.errors;
    } catch (e) {
      if (!(e instanceof Unauthorized)) setNotice({ ok: false, text: failure(e) });
      return null;
    } finally {
      setBusy(false);
    }
  }

  async function save() {
    // The editor checks before it saves: a text with a broken rule is never sent to adoption.
    const found = checked === draft && errors !== null ? errors : await check();
    if (found === null || found.length > 0) return;
    setBusy(true);
    try {
      const body: Record<string, string> = { text: draft };
      if (project) body.project_id = project;
      if (reason.trim()) body.reason = reason.trim();
      const adopted = await apiSend<Definition>("POST", `${base(session.workspace_id, kind)}/versions`, body);
      setNotice({
        ok: true,
        text: `Saved as version ${adopted.version}, by ${who(adopted.adopted_by)}. The next item admitted here runs under it; items already running keep theirs.`,
      });
      setReason("");
      const { now, versions } = await load();
      setEffective(now);
      setHistory(versions);
      setDraft(now.text);
    } catch (e) {
      if (!(e instanceof Unauthorized)) setNotice({ ok: false, text: failure(e) });
    } finally {
      setBusy(false);
    }
  }

  async function open(version: number) {
    try {
      const d = await apiGet<Definition>(
        `${base(session.workspace_id, kind)}/versions/${version}${scopeQuery(project)}`,
      );
      setDraft(d.text);
      setErrors(null);
      setChecked(null);
      setNotice({ ok: true, text: `Version ${version} is in the editor. Saving adopts it again as a new version.` });
    } catch (e) {
      if (!(e instanceof Unauthorized)) setNotice({ ok: false, text: failure(e) });
    }
  }

  const label = KINDS.find((k) => k.id === kind)?.label ?? kind;
  const dirty = effective !== null && draft !== effective.text;

  return (
    <div className="flex flex-col gap-4">
      <div>
        <h2 className="text-lg font-semibold">Workflows</h2>
        <p className="text-sm text-slate-600 dark:text-slate-300">
          The state table an item runs on and the decision policy that answers its decisions, for the workspace or
          one project. A project uses its own, else the workspace&apos;s, else Sortyard&apos;s default. A saved
          version reaches the next item admitted; items already running keep the version they started on.
          {!canEdit && " Only an admin or an operator can change them."}
        </p>
      </div>
      <div className="flex flex-wrap gap-4">
        <div className="flex flex-col gap-1">
          <label htmlFor={`${ids}-scope`} className="text-sm font-medium">
            For
          </label>
          <Select id={`${ids}-scope`} value={project} disabled={!!confined} onChange={(e) => setProject(e.target.value)}>
            {!confined && <option value={WORKSPACE}>The workspace</option>}
            {projects.map((p) => (
              <option key={p} value={p}>
                Project {p}
              </option>
            ))}
          </Select>
        </div>
        <div className="flex flex-col gap-1">
          <label htmlFor={`${ids}-kind`} className="text-sm font-medium">
            Definition
          </label>
          <Select id={`${ids}-kind`} value={kind} onChange={(e) => setKind(e.target.value as Kind)}>
            {KINDS.map((k) => (
              <option key={k.id} value={k.id}>
                {k.label}
              </option>
            ))}
          </Select>
        </div>
      </div>
      {loadFailed && (
        <Alert variant="destructive" className="flex flex-wrap items-center justify-between gap-2">
          <AlertDescription>Sortyard is unavailable: the {label.toLowerCase()} did not load.</AlertDescription>
          <Button variant="outline" size="sm" onClick={() => setAttempt((n) => n + 1)}>
            Retry
          </Button>
        </Alert>
      )}
      {!effective && !loadFailed && <p className="text-sm text-slate-500 dark:text-slate-400">Loading…</p>}
      {effective && (
        <div className="grid gap-4 xl:grid-cols-[2fr_1fr]">
          <Card role="region" aria-labelledby={`${ids}-title`} aria-busy={busy || undefined}>
            <CardHeader className="flex-row flex-wrap items-center justify-between gap-2">
              <CardTitle id={`${ids}-title`}>{label}</CardTitle>
              <Badge variant={effective.scope === "default" ? "default" : "outline"}>
                {effective.scope === "default" ? "Default" : effective.scope === "project" ? "This project's" : "The workspace's"}
              </Badge>
            </CardHeader>
            <CardContent className="flex flex-col gap-3">
              <p data-testid="definition-source" className="text-sm">
                {source(effective, project)}
              </p>
              {effective.reason && <p className="text-sm text-slate-600 dark:text-slate-300">Why: {effective.reason}</p>}
              <label htmlFor={`${ids}-text`} className="sr-only">
                {label} text
              </label>
              <textarea
                id={`${ids}-text`}
                value={draft}
                readOnly={!canEdit || busy}
                spellCheck={false}
                onChange={(e) => {
                  setDraft(e.target.value);
                  setNotice(null);
                }}
                className="min-h-96 w-full rounded-md border border-slate-300 bg-white p-2 font-mono text-xs dark:border-slate-600 dark:bg-slate-900"
              />
              {errors !== null && checked === draft && (
                errors.length === 0 ? (
                  <Alert role="status">
                    <AlertDescription>The check passes: every rule holds.</AlertDescription>
                  </Alert>
                ) : (
                  <Alert variant="destructive" role="alert">
                    <AlertDescription>
                      <p className="font-medium">The check found {errors.length === 1 ? "a broken rule" : `${errors.length} broken rules`}; it cannot be saved:</p>
                      <ul className="list-disc pl-5">
                        {errors.map((e) => (
                          <li key={e}>{e}</li>
                        ))}
                      </ul>
                    </AlertDescription>
                  </Alert>
                )
              )}
              {canEdit && (
                <div className="flex flex-col gap-2">
                  <label htmlFor={`${ids}-reason`} className="text-sm font-medium">
                    Why (kept with the version)
                  </label>
                  <input
                    id={`${ids}-reason`}
                    value={reason}
                    disabled={busy}
                    onChange={(e) => setReason(e.target.value)}
                    className="h-9 rounded-md border border-slate-300 bg-white px-2 text-sm dark:border-slate-600 dark:bg-slate-800"
                  />
                  <div className="flex flex-wrap gap-2">
                    <Button variant="outline" size="sm" disabled={busy} onClick={() => void check()}>
                      Check
                    </Button>
                    <Button
                      size="sm"
                      disabled={busy || (!dirty && effective.scope !== "default")}
                      onClick={() => void save()}
                    >
                      {busy ? "Working…" : project ? `Save for project ${project}` : "Save for the workspace"}
                    </Button>
                    {dirty && (
                      <Button variant="outline" size="sm" disabled={busy} onClick={() => setDraft(effective.text)}>
                        Discard changes
                      </Button>
                    )}
                  </div>
                </div>
              )}
              {notice && (
                <Alert variant={notice.ok ? "default" : "destructive"} role={notice.ok ? "status" : "alert"}>
                  <AlertDescription>{notice.text}</AlertDescription>
                </Alert>
              )}
            </CardContent>
          </Card>
          <Card role="region" aria-labelledby={`${ids}-history`}>
            <CardHeader>
              <CardTitle id={`${ids}-history`}>Versions {project ? `of project ${project}` : "of the workspace"}</CardTitle>
            </CardHeader>
            <CardContent>
              {history.length === 0 ? (
                <p className="text-sm text-slate-500 dark:text-slate-400">None adopted here yet.</p>
              ) : (
                <ol className="flex flex-col gap-2" aria-label="Versions">
                  {history.map((v) => (
                    <li key={v.version} className="flex flex-col gap-0.5 border-b border-slate-200 pb-2 text-sm dark:border-slate-700">
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-medium">Version {v.version}</span>
                        <Button variant="outline" size="sm" onClick={() => void open(v.version ?? 0)}>
                          Open
                        </Button>
                      </div>
                      <span className="text-slate-600 dark:text-slate-300">
                        {who(v.adopted_by)} · {when(v.adopted_at)}
                      </span>
                      {v.reason && <span className="text-slate-600 dark:text-slate-300">{v.reason}</span>}
                    </li>
                  ))}
                </ol>
              )}
            </CardContent>
          </Card>
        </div>
      )}
    </div>
  );
}
