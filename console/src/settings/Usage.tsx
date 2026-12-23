import { Fragment, useEffect, useState } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { ApiError, Unauthorized, apiGet, type Session } from "../shell/session";
import { untilText, type Credential, type CredentialKind } from "./credential-store";

// Settings › Usage: whether each model account has room now (listCredentials) and what each
// project's Jobs used in a period (getUsage). A hand-built screen (I96) that only reads. It
// shows no share of a subscription's limit: Sortyard is not told one.

const KINDS: Record<string, string> = {
  "byos/claude": "Claude Code",
  "byos/codex": "Codex (ChatGPT)",
  "byok/anthropic": "Anthropic API key",
  "byok/openai": "OpenAI API key",
};

/** getUsage's `jobs` are those that kept numbers; the others that ended are `stays_without_stats`. */
interface StageUsage {
  project_id: string;
  stage: string;
  jobs: number;
  duration_ms: number;
  output_tokens: number;
  stays_without_stats: number;
}
type Sums = Pick<StageUsage, "jobs" | "duration_ms" | "output_tokens" | "stays_without_stats">;

const PERIODS = [
  { id: "today", label: "Today" },
  { id: "week", label: "This week" },
  { id: "30-days", label: "Last 30 days" },
] as const;
type PeriodId = (typeof PERIODS)[number]["id"];

/** When a period that ends now began, in the viewer's zone: midnight, Monday's midnight, or 30
 * days ago. */
function startOf(period: PeriodId, now: Date): Date {
  const start = new Date(now);
  if (period === "30-days") {
    start.setDate(start.getDate() - 30);
    return start;
  }
  if (period === "week") start.setDate(start.getDate() - ((start.getDay() + 6) % 7));
  start.setHours(0, 0, 0, 0);
  return start;
}

const problem = (e: unknown) =>
  e instanceof ApiError ? (e.detail ?? `HTTP ${e.status}`) : e instanceof Error ? e.message : String(e);

/** GET `path` when it is set or changes, nothing when it is null; a late answer to an earlier
 * path is dropped. */
function useRead<T>(path: string | null): { data: T | null; error: string | null } {
  const [read, setRead] = useState<{ path: string; data: T | null; error: string | null } | null>(null);
  useEffect(() => {
    if (path === null) return;
    let alive = true;
    apiGet<T>(path).then(
      (data) => alive && setRead({ path, data, error: null }),
      (e) => alive && !(e instanceof Unauthorized) && setRead({ path, data: null, error: problem(e) }),
    );
    return () => {
      alive = false;
    };
  }, [path]);
  return read?.path === path ? read : { data: null, error: null };
}

const Failed = ({ what, error }: { what: string; error: string }) => (
  <Alert variant="destructive">
    <AlertDescription>
      {what} could not be read: {error}
    </AlertDescription>
  </Alert>
);
const Muted = ({ children }: { children: React.ReactNode }) => (
  <p className="text-sm text-slate-500 dark:text-slate-400">{children}</p>
);

function Room({ capacity }: { capacity: Credential["capacity"] }) {
  if (capacity?.state === "ok") return <Badge variant="outline">has room</Badge>;
  if (capacity?.state === "exhausted")
    return <Badge variant="destructive">{capacity.until ? `out until ${untilText(capacity.until)}` : "out"}</Badge>;
  return <Badge variant="outline">not known</Badge>;
}

function Accounts({ base }: { base: string }) {
  const { data, error } = useRead<{ kinds: CredentialKind[] }>(`${base}/credentials`);
  const accounts = data?.kinds.flatMap((k) => k.credentials) ?? [];
  return (
    <Card role="region" aria-label="Model accounts">
      <CardHeader>
        <CardTitle>Model accounts</CardTitle>
      </CardHeader>
      <CardContent>
        {error && <Failed what="The model accounts" error={error} />}
        {!data && !error && <Muted>Loading…</Muted>}
        {data && accounts.length === 0 && <Muted>No model account is set.</Muted>}
        <ul className="flex flex-col gap-2">
          {accounts.map((c) => {
            const kind = KINDS[c.kind] ?? c.kind;
            return (
              <li key={`${c.kind}/${c.name}`} aria-label={`${kind} ${c.name}`} className="flex flex-wrap items-center gap-2 text-sm">
                <span className="text-slate-500 dark:text-slate-400">{kind}</span>
                <span className="font-mono">{c.name}</span>
                <Room capacity={c.capacity} />
              </li>
            );
          })}
        </ul>
      </CardContent>
    </Card>
  );
}

function agentTime(ms: number): string {
  const minutes = Math.round(ms / 60_000);
  if (minutes < 1) return ms > 0 ? "under 1 min" : "0 min";
  return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

/** The numbers of a row: every Job that ended, with or without numbers of its own. Time and tokens
 * are unknown, not zero, when none of its Jobs kept any. */
const Numbers = ({ of }: { of: Sums }) => (
  <>
    <TableCell className="text-right tabular-nums">{(of.jobs + of.stays_without_stats).toLocaleString()}</TableCell>
    <TableCell className="text-right tabular-nums">{of.jobs ? agentTime(of.duration_ms) : "—"}</TableCell>
    <TableCell className="text-right tabular-nums">{of.jobs ? of.output_tokens.toLocaleString() : "—"}</TableCell>
  </>
);

/** One entry per project, the one that wrote the most tokens first. */
function byProject(items: StageUsage[]): (Sums & { id: string; stages: StageUsage[] })[] {
  const projects = new Map<string, Sums & { id: string; stages: StageUsage[] }>();
  for (const s of items) {
    const none = { jobs: 0, duration_ms: 0, output_tokens: 0, stays_without_stats: 0 };
    const p = projects.get(s.project_id) ?? { id: s.project_id, ...none, stages: [] };
    p.jobs += s.jobs;
    p.duration_ms += s.duration_ms;
    p.output_tokens += s.output_tokens;
    p.stays_without_stats += s.stays_without_stats;
    p.stages.push(s);
    projects.set(s.project_id, p);
  }
  return [...projects.values()].sort((a, b) => b.output_tokens - a.output_tokens || a.id.localeCompare(b.id));
}

function Projects({ items }: { items: StageUsage[] }) {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set());
  const toggle = (id: string) => {
    const next = new Set(open);
    if (!next.delete(id)) next.add(id);
    setOpen(next);
  };
  const uncounted = items.reduce((n, s) => n + s.stays_without_stats, 0);
  if (items.length === 0) return <Muted>No job ended in this period.</Muted>;
  return (
    <>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Project</TableHead>
            <TableHead className="text-right">Jobs</TableHead>
            <TableHead className="text-right">Agent time</TableHead>
            <TableHead className="text-right">Tokens written</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {byProject(items).map((p) => (
            <Fragment key={p.id}>
              <TableRow>
                <TableCell>
                  <button type="button" aria-expanded={open.has(p.id)} onClick={() => toggle(p.id)} className="font-medium">
                    <span aria-hidden="true">{open.has(p.id) ? "▾ " : "▸ "}</span>
                    {p.id}
                  </button>
                </TableCell>
                <Numbers of={p} />
              </TableRow>
              {open.has(p.id) &&
                p.stages.map((s) => (
                  <TableRow key={s.stage} className="text-slate-600 dark:text-slate-300">
                    <TableCell className="pl-8">{s.stage}</TableCell>
                    <Numbers of={s} />
                  </TableRow>
                ))}
            </Fragment>
          ))}
        </TableBody>
      </Table>
      {uncounted > 0 && (
        <Muted>
          {uncounted.toLocaleString()} {uncounted === 1 ? "job" : "jobs"} kept no numbers
        </Muted>
      )}
    </>
  );
}

function ProjectUsage({ base }: { base: string }) {
  // The range is fixed when a period is chosen; choosing it again reads up to now.
  const choose = (id: PeriodId) => {
    const to = new Date();
    return { id, from: startOf(id, to), to };
  };
  const [period, setPeriod] = useState(() => choose("week"));
  const query = new URLSearchParams({ from: period.from.toISOString(), to: period.to.toISOString() });
  // At the midnight a period starts it holds no time yet: no job ended in it, and getUsage
  // refuses equal bounds, so it is not asked.
  const empty = period.from >= period.to;
  const { data, error } = useRead<{ items: StageUsage[] }>(empty ? null : `${base}/usage?${query}`);
  const items = empty ? [] : data?.items;
  return (
    <Card role="region" aria-label="Usage by project">
      <CardHeader>
        <CardTitle>Usage by project</CardTitle>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        <div role="group" aria-label="Period" className="flex flex-wrap items-center gap-2">
          {PERIODS.map((p) => (
            <Button
              key={p.id}
              size="sm"
              variant={period.id === p.id ? "default" : "outline"}
              aria-pressed={period.id === p.id}
              onClick={() => setPeriod(choose(p.id))}
            >
              {p.label}
            </Button>
          ))}
          <span className="text-xs text-slate-500 dark:text-slate-400">
            {period.from.toLocaleString()} – {period.to.toLocaleString()}
          </span>
        </div>
        {error && <Failed what="The usage" error={error} />}
        {!items && !error && <Muted>Loading…</Muted>}
        {items && <Projects items={items} />}
      </CardContent>
    </Card>
  );
}

export function Usage({ session }: { session: Session }) {
  const base = `/v1/workspaces/${encodeURIComponent(session.workspace_id)}`;
  return (
    <div className="flex flex-col gap-4">
      <Accounts base={base} />
      <ProjectUsage base={base} />
    </div>
  );
}
