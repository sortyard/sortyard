import { useCallback, useEffect, useId, useRef, useState, type FormEvent } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Input } from "../components/ui/input";
import { QrCode } from "../components/ui/qr-code";
import { ApiError, Unauthorized, type Session } from "../shell/session";
import { quotaText, slugifyCredentialName } from "./credential-store";
import { who } from "./provider-store";
import {
  cancel,
  listing,
  poll,
  remove,
  start,
  submitCode,
  timing,
  type Actor,
  type Flow,
  type Listing,
  type Provider,
  type SubscriptionCredential,
} from "./subscriptions-api";

// Settings › Subscriptions (owner intents I96, I98): the workspace's Claude Code and Codex
// sign-ins, each credential's state, and, for a workspace-wide admin or operator, signing in,
// cancelling and removing (SY-DEC-033). A hand-built screen (I96). The page never receives a token; the one value it
// sends, Claude's code, is cleared from the field as it is submitted.

const TITLE: Record<Provider, string> = { claude: "Claude Code", codex: "Codex (ChatGPT)" };
const STATE: Record<string, { label: string; className: string }> = {
  valid: { label: "Working", className: "border-green-300 bg-green-50 text-green-800 dark:border-green-800 dark:bg-green-950 dark:text-green-200" },
  expiring: { label: "Expiring soon", className: "border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200" },
  "refresh-failed": { label: "Refresh failed", className: "border-red-300 bg-red-50 text-red-800 dark:border-red-800 dark:bg-red-950 dark:text-red-200" },
  expired: { label: "Expired", className: "border-red-300 bg-red-50 text-red-800 dark:border-red-800 dark:bg-red-950 dark:text-red-200" },
  unknown: { label: "Unknown", className: "" },
  missing: { label: "Not signed in", className: "border-red-300 bg-red-50 text-red-800 dark:border-red-800 dark:bg-red-950 dark:text-red-200" },
};
const DEFAULT_NAME = "default";
// The roles that sign a subscription in and remove one: startCodexSignIn's, startClaudeSignIn's
// and removeCredential's x-sortyard-roles (an operator's removal reaches byos only).
const SIGNS_IN: ReadonlySet<string> = new Set(["admin", "operator"]);
// The API forgets a sign-in an hour after it ended: a 404 for it means it is over.
const GONE = "This sign-in is over and no longer on record. Sign in again if the credential still needs it.";
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString() : "—");
const problem = (e: unknown) =>
  e instanceof ApiError ? (e.detail ?? `HTTP ${e.status}`) : e instanceof Error ? e.message : String(e);

function StateBadge({ state }: { state: string }) {
  const v = STATE[state] ?? { label: state, className: "" };
  return <Badge className={v.className}>{v.label}</Badge>;
}

function CredentialRow({
  provider,
  credential,
  writer,
  canEdit,
  onSignIn,
  onRemove,
}: {
  provider: Provider;
  credential: SubscriptionCredential;
  writer: Actor | null | undefined;
  canEdit: boolean;
  onSignIn: () => void;
  onRemove: () => Promise<void>;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const c = credential;
  async function confirmRemove() {
    setBusy(true);
    setError(null);
    try {
      await onRemove();
    } catch (e) {
      if (!(e instanceof Unauthorized)) setError(`Not removed: ${problem(e)}.`);
      setBusy(false);
      setConfirming(false);
    }
  }
  return (
    <li aria-label={`${TITLE[provider]} ${c.name}`} className="flex flex-col gap-2 rounded-md border border-slate-200 p-3 dark:border-slate-700">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-mono text-slate-900 dark:text-slate-100">{c.name}</span>
        <span className="flex flex-wrap items-center gap-2">
          {quotaText(c) && <Badge variant="destructive">{quotaText(c)}</Badge>}
          <StateBadge state={c.state} />
        </span>
      </div>
      <dl className="grid grid-cols-2 gap-x-4 gap-y-1 text-xs">
        <dt className="text-slate-500 dark:text-slate-400">Signed in as</dt>
        <dd>{c.signed_in_as ?? "—"}</dd>
        <dt className="text-slate-500 dark:text-slate-400">Access until</dt>
        <dd>{when(c.access_expires_at)}</dd>
        <dt className="text-slate-500 dark:text-slate-400">Last refresh</dt>
        <dd>{when(c.last_success)}</dd>
        <dt className="text-slate-500 dark:text-slate-400">Updated</dt>
        <dd>
          {when(c.updated_at)}
          {writer !== undefined && ` by ${who(writer)}`}
        </dd>
      </dl>
      {c.reason && <p className="text-xs text-slate-600 dark:text-slate-300">{c.reason}</p>}
      {c.state === "unknown" && (
        <p className="text-xs text-slate-500 dark:text-slate-400">Set without a sign-in here, so its expiry is not known.</p>
      )}
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {canEdit &&
        (confirming ? (
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span>Remove {c.name}? Work using it stops until someone signs in again.</span>
            <Button size="sm" variant="destructive" disabled={busy} onClick={confirmRemove}>
              Remove {c.name}
            </Button>
            <Button size="sm" variant="outline" disabled={busy} onClick={() => setConfirming(false)}>
              Keep it
            </Button>
          </div>
        ) : (
          <div className="flex flex-wrap gap-2">
            <Button size="sm" variant="outline" onClick={onSignIn}>
              Sign in again
            </Button>
            <Button size="sm" variant="outline" onClick={() => setConfirming(true)}>
              Remove
            </Button>
          </div>
        ))}
    </li>
  );
}

function SignInPanel({
  workspaceId,
  flow,
  onFlow,
  onEnded,
}: {
  workspaceId: string;
  flow: Flow;
  onFlow: (f: Flow) => void;
  onEnded: (f: Flow) => void;
}) {
  const codeId = useId();
  const [code, setCode] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  // Poll the flow while it is pending: the Codex grant at the issuer's interval, the Claude
  // sign-in Job's progress every couple of seconds. A failed poll is retried, not fatal.
  useEffect(() => {
    let alive = true;
    const timer = setTimeout(async () => {
      try {
        const next = await poll(workspaceId, flow);
        if (!alive) return;
        setNote(null);
        if (next.state === "pending") onFlow(next);
        else onEnded(next);
      } catch (e) {
        if (!alive || e instanceof Unauthorized) return;
        if (e instanceof ApiError && e.status === 404) {
          onEnded({ ...flow, state: "failed", reason: GONE });
          return;
        }
        setNote(`Could not check the sign-in (${problem(e)}); trying again.`);
        onFlow({ ...flow });
      }
    }, timing.pollMs(flow.interval_seconds));
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [workspaceId, flow, onFlow, onEnded]);

  async function send(e: FormEvent) {
    e.preventDefault();
    const value = code.trim();
    if (!value) return;
    // The code leaves the page with this request and is not kept in it.
    setCode("");
    setSubmitted(true);
    setNote(null);
    try {
      const next = await submitCode(workspaceId, flow, value);
      if (next.state === "pending") onFlow(next);
      else onEnded(next);
    } catch (err) {
      if (err instanceof Unauthorized) return;
      setSubmitted(false);
      setNote(`The code was not taken: ${problem(err)}.`);
    }
  }

  async function stop() {
    try {
      onEnded(await cancel(workspaceId, flow));
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) onEnded({ ...flow, state: "failed", reason: GONE });
      else if (!(err instanceof Unauthorized)) setNote(`Not cancelled: ${problem(err)}.`);
    }
  }

  async function copy(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  return (
    <div role="group" aria-label="Sign-in" aria-live="polite" className="flex flex-col gap-3 rounded-md border border-slate-300 p-3 dark:border-slate-600">
      {flow.provider === "codex" && flow.user_code && flow.verification_url ? (
        <div className="flex flex-wrap items-start gap-4">
          <ol className="flex min-w-0 flex-1 list-decimal flex-col gap-2 pl-5 text-xs">
            <li>
              Open{" "}
              <a href={flow.verification_url} target="_blank" rel="noreferrer" className="underline">
                {flow.verification_url}
              </a>{" "}
              and sign in to ChatGPT.
            </li>
            <li className="flex flex-col gap-1">
              Enter this code:
              <span className="flex items-center gap-2">
                <code aria-label="User code" className="select-all font-mono text-2xl tracking-widest text-slate-900 dark:text-slate-100">
                  {flow.user_code}
                </code>
                <Button size="sm" variant="outline" onClick={() => copy(flow.user_code ?? "")}>
                  {copied ? "Copied" : "Copy code"}
                </Button>
              </span>
            </li>
            <li>This page notices the approval by itself.</li>
          </ol>
          <QrCode value={flow.verification_url} label="QR code of the sign-in link" className="size-32" />
        </div>
      ) : flow.provider === "claude" && flow.authorize_url && !submitted ? (
        <div className="flex flex-wrap items-start gap-4">
          <form onSubmit={send} className="flex min-w-0 flex-1 flex-col gap-2 text-xs">
            <p>
              Open{" "}
              <a href={flow.authorize_url} target="_blank" rel="noreferrer" className="underline">
                Claude's sign-in page
              </a>
              , approve, and paste the code it shows here.
            </p>
            <label htmlFor={codeId} className="text-slate-500 dark:text-slate-400">
              Code from Claude
            </label>
            <Input
              id={codeId}
              type="password"
              autoComplete="off"
              spellCheck={false}
              value={code}
              onChange={(e) => setCode(e.target.value)}
            />
            <div>
              <Button size="sm" type="submit" disabled={!code.trim()}>
                Submit code
              </Button>
            </div>
          </form>
          <QrCode value={flow.authorize_url} label="QR code of the sign-in link" className="size-32" />
        </div>
      ) : (
        <p className="text-xs">
          {flow.provider === "claude"
            ? submitted
              ? "Checking the code with Claude…"
              : "Starting Claude's sign-in…"
            : "Waiting for the sign-in…"}
        </p>
      )}
      {note && <p className="text-xs text-amber-700 dark:text-amber-400">{note}</p>}
      <p className="text-xs text-slate-500 dark:text-slate-400">Writes the credential {flow.name}. Expires {when(flow.expires_at)}.</p>
      <div>
        <Button size="sm" variant="outline" onClick={stop}>
          Cancel sign-in
        </Button>
      </div>
    </div>
  );
}

function ProviderCard({
  workspaceId,
  provider,
  credentials,
  writers,
  pending,
  canEdit,
  reload,
}: {
  workspaceId: string;
  provider: Provider;
  credentials: SubscriptionCredential[];
  writers: Listing["writers"];
  pending: Flow | undefined;
  canEdit: boolean;
  reload: () => Promise<void>;
}) {
  const [flow, setFlowState] = useState<Flow | null>(pending ?? null);
  const [outcome, setOutcome] = useState<{ ok: boolean; text: string } | null>(null);
  const [starting, setStarting] = useState(false);
  const [adding, setAdding] = useState(false);
  const [newName, setNewName] = useState("");
  const nameId = useId();
  // Rows removed here, hidden at once whatever the next read says (until the list changes).
  const [removed, setRemoved] = useState<ReadonlySet<string>>(new Set());
  useEffect(() => setRemoved(new Set()), [credentials]);
  // The one sign-in this card follows: an answer about any other (a late poll, submit or cancel
  // of one that was cancelled or replaced) changes nothing.
  const active = useRef<string | null>(pending?.flow_id ?? null);
  const setFlow = useCallback((f: Flow | null) => {
    active.current = f?.flow_id ?? null;
    setFlowState(f);
  }, []);
  const follow = useCallback((f: Flow) => {
    if (f.flow_id === active.current) setFlowState(f);
  }, []);
  useEffect(() => {
    if (pending && active.current === null) setFlow(pending);
  }, [pending, setFlow]);

  const ended = useCallback(
    (f: Flow) => {
      if (f.flow_id !== active.current) return;
      setFlow(null);
      setOutcome(
        f.state === "complete"
          ? { ok: true, text: f.reason ?? "Signed in." }
          : { ok: false, text: f.reason ?? `The sign-in ${f.state === "expired" ? "expired" : "failed"}.` },
      );
      void reload();
    },
    [reload, setFlow],
  );

  async function begin(name: string) {
    setStarting(true);
    setOutcome(null);
    try {
      const f = await start(workspaceId, provider, name);
      setAdding(false);
      setNewName("");
      setFlow(f);
    } catch (e) {
      if (!(e instanceof Unauthorized)) setOutcome({ ok: false, text: `Not started: ${problem(e)}.` });
    } finally {
      setStarting(false);
    }
  }

  const shown = credentials.filter((c) => !removed.has(c.name));
  const missing = shown.length === 0;
  const slug = slugifyCredentialName(newName);
  const taken = slug !== "" && shown.some((c) => c.name === slug);
  const nameOk = slug !== "" && !taken;
  return (
    <Card role="region" aria-label={TITLE[provider]}>
      <CardHeader className="flex-row items-start justify-between gap-3">
        <CardTitle>{TITLE[provider]}</CardTitle>
        {missing && <StateBadge state="missing" />}
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        {missing ? (
          <p className="text-xs">No credential: work that runs on {TITLE[provider]} cannot start.</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {shown.map((c) => (
              <CredentialRow
                key={c.name}
                provider={provider}
                credential={c}
                writer={writers[`byos/${provider}/${c.name}`]}
                canEdit={canEdit && !flow && !starting}
                onSignIn={() => void begin(c.name)}
                onRemove={async () => {
                  await remove(workspaceId, provider, c.name);
                  setRemoved((r) => new Set(r).add(c.name));
                  setOutcome({ ok: true, text: `Removed ${c.name}.` });
                  await reload();
                }}
              />
            ))}
          </ul>
        )}
        {outcome && (
          <Alert role={outcome.ok ? "status" : "alert"} variant={outcome.ok ? "default" : "destructive"}>
            <AlertDescription>{outcome.text}</AlertDescription>
          </Alert>
        )}
        {canEdit &&
          (flow ? (
            <SignInPanel workspaceId={workspaceId} flow={flow} onFlow={follow} onEnded={ended} />
          ) : missing ? (
            <div>
              <Button size="sm" disabled={starting} onClick={() => void begin(DEFAULT_NAME)}>
                {starting ? "Starting…" : "Sign in"}
              </Button>
            </div>
          ) : adding ? (
            <form
              className="flex flex-wrap items-end gap-2 text-xs"
              onSubmit={(e) => {
                e.preventDefault();
                if (nameOk) void begin(slug);
              }}
            >
              <span className="flex flex-col gap-1">
                <label htmlFor={nameId} className="text-slate-500 dark:text-slate-400">
                  Name of the new subscription
                </label>
                <Input id={nameId} value={newName} onChange={(e) => setNewName(e.target.value)} />
              </span>
              <Button size="sm" type="submit" disabled={!nameOk || starting}>
                {starting ? "Starting…" : "Sign in"}
              </Button>
              <Button size="sm" variant="outline" type="button" onClick={() => setAdding(false)}>
                Back
              </Button>
              {newName && slug === "" && (
                <span className="w-full text-amber-700 dark:text-amber-400">
                  That name has no letters or digits — type a name with at least one.
                </span>
              )}
              {taken && (
                <span className="w-full text-amber-700 dark:text-amber-400">
                  A subscription named {slug} already exists — pick another name.
                </span>
              )}
              {slug !== "" && !taken && slug !== newName.trim() && (
                <span className="w-full text-slate-500 dark:text-slate-400">Will be stored as: {slug}</span>
              )}
            </form>
          ) : (
            <div>
              <Button size="sm" variant="outline" disabled={starting} onClick={() => setAdding(true)}>
                Add another subscription
              </Button>
            </div>
          ))}
      </CardContent>
    </Card>
  );
}

export function Subscriptions({ session }: { session: Session }) {
  const workspaceId = session.workspace_id;
  // Sign-ins and removals are a workspace-wide admin's or operator's (SY-DEC-033); the API
  // refuses anyone else.
  const canEdit = SIGNS_IN.has(session.role) && session.project_id === null;
  const [data, setData] = useState<Listing | null>(null);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);

  const reload = useCallback(async () => {
    const gen = ++generation.current;
    try {
      const next = await listing(workspaceId);
      if (gen === generation.current) {
        setData(next);
        setError(null);
      }
    } catch (e) {
      if (gen === generation.current && !(e instanceof Unauthorized)) setError(problem(e));
    }
  }, [workspaceId]);

  useEffect(() => {
    void reload();
  }, [reload]);

  if (error && !data)
    return (
      <Alert variant="destructive">
        <AlertDescription>
          The subscriptions could not be read: {error}{" "}
          <Button size="sm" variant="outline" onClick={() => void reload()}>
            Retry
          </Button>
        </AlertDescription>
      </Alert>
    );
  if (!data) return <p className="text-sm text-slate-500 dark:text-slate-400">Loading…</p>;
  return (
    <div className="flex flex-col gap-4">
      {error && (
        <Alert variant="destructive">
          <AlertDescription>
            The subscriptions could not be read again: {error}{" "}
            <Button size="sm" variant="outline" onClick={() => void reload()}>
              Retry
            </Button>
          </AlertDescription>
        </Alert>
      )}
      {!canEdit && (
        <p className="text-xs text-slate-500 dark:text-slate-400">Only a workspace admin or operator can sign in or remove a subscription.</p>
      )}
      {data.items.map((s) => (
        <ProviderCard
          key={s.provider}
          workspaceId={workspaceId}
          provider={s.provider}
          credentials={s.credentials}
          writers={data.writers}
          pending={data.pending.find((f) => f.provider === s.provider && f.state === "pending")}
          canEdit={canEdit}
          reload={reload}
        />
      ))}
    </div>
  );
}
