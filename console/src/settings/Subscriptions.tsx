import { useCallback, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Input } from "../components/ui/input";
import { QrCode } from "../components/ui/qr-code";
import { Time } from "../components/ui/time";
import { ApiError, Unauthorized, type Session } from "../shell/session";
import { countdown, exactTime, sentence, signInStep, SUBSCRIPTION_REFUSALS, SUBSCRIPTION_STATES } from "../words";
import { slugifyCredentialName } from "./credential-store";
import {
  cancel,
  followed,
  forgetFollowed,
  keepFollowed,
  listing,
  poll,
  remove,
  start,
  submitCode,
  timing,
  type Flow,
  type Listing,
  type Provider,
  type SubscriptionCredential,
} from "./subscriptions-api";

// Settings › Subscriptions: the workspace's Claude Code and Codex sign-ins, each with its state in
// words, and, for whoever may sign one in (SY-DEC-033), signing in, cancelling and removing. A
// hand-built screen (I96). The page never receives a token; Claude's code is cleared from the
// field as it is submitted.

const TITLE: Record<Provider, string> = { claude: "Claude Code", codex: "Codex" };
const TONE = {
  good: "border-green-300 bg-green-50 text-green-800 dark:border-green-800 dark:bg-green-950 dark:text-green-200",
  warn: "border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-200",
  bad: "border-red-300 bg-red-50 text-red-800 dark:border-red-800 dark:bg-red-950 dark:text-red-200",
  neutral: "",
};
const MUTED = "text-slate-500 dark:text-slate-400";
const WARNING = "text-amber-700 dark:text-amber-400";
// A thumb's target that wraps a long name instead of pushing the page sideways.
const TAP = "h-auto min-h-11 max-w-full whitespace-normal wrap-anywhere";
// 16 px on a phone, where a smaller field makes the browser zoom in.
const FIELD = "h-11 text-base md:text-sm";
// An e-mail address, as the API takes one (subscriptions.py).
const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const DEFAULT_NAME = "default";
// The API forgets a sign-in an hour after it ended: a 404 for it means it is over.
const GONE = "this sign-in is over and no longer on record";

/** Why a call failed, in words. */
function problem(e: unknown): string {
  if (!(e instanceof ApiError)) return "Sortyard is not answering.";
  if (e.reason !== null && Object.hasOwn(SUBSCRIPTION_REFUSALS, e.reason)) return SUBSCRIPTION_REFUSALS[e.reason];
  if (e.status === 403) return SUBSCRIPTION_REFUSALS.role;
  return e.detail ? sentence(e.detail) : "Sortyard could not do this.";
}
/** Whether a write may have happened although it failed: no answer, or a broken one. */
const unsure = (e: unknown) =>
  !(e instanceof ApiError) || e.reason === "outcome_unknown" || (e.status >= 500 && e.reason === null);

/** A moment to come or gone, as text; null when it is not known. */
function exact(iso: string | null | undefined): string | null {
  const at = new Date(iso ?? NaN);
  return Number.isNaN(at.getTime()) ? null : exactTime(at);
}

function CredentialRow({
  provider,
  credential: c,
  canEdit,
  onSignIn,
  onRemove,
}: {
  provider: Provider;
  credential: SubscriptionCredential;
  canEdit: boolean;
  onSignIn: () => void;
  onRemove: () => Promise<void>;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const state = SUBSCRIPTION_STATES[c.state] ?? SUBSCRIPTION_STATES.unknown;
  const broken = state.tone === "bad";
  const out = c.capacity?.state === "exhausted";
  const until = exact(c.capacity?.until);
  async function confirmRemove() {
    setBusy(true);
    setError(null);
    try {
      await onRemove();
    } catch (e) {
      if (!(e instanceof Unauthorized)) setError(`${problem(e)}${unsure(e) ? " It is not known whether it was removed." : ""}`);
      setBusy(false);
      setConfirming(false);
    }
  }
  return (
    <li aria-label={`${TITLE[provider]} ${c.name}`} className="flex flex-col gap-2 rounded-md border border-slate-200 p-3 dark:border-slate-700">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="min-w-0 font-mono wrap-anywhere text-slate-900 dark:text-slate-100">{c.name}</span>
        <Badge className={`shrink whitespace-normal ${TONE[state.tone]}`}>{state.label}</Badge>
      </div>
      {c.reason && <p className={`wrap-anywhere ${broken ? "text-red-700 dark:text-red-300" : ""}`}>{sentence(c.reason)}</p>}
      <dl className="grid grid-cols-[auto_minmax(0,1fr)] items-center gap-x-4 gap-y-1">
        <dt className={MUTED}>Signed in as</dt>
        {/* Claude's sign-in gives a token and never says whose it is: the account is the one entered with the code. */}
        <dd className="wrap-anywhere">
          {c.signed_in_as}
          {c.signed_in_as && provider === "claude" && <span className={`block ${MUTED}`}>As entered at sign-in. Claude does not confirm it.</span>}
          {!c.signed_in_as && (provider === "claude" && c.last_success ? "Claude does not say which account" : "Not known")}
        </dd>
        <dt className={MUTED}>Last success</dt>
        <dd>{exact(c.last_success) ? <Time at={c.last_success!} /> : "Not known"}</dd>
        <dt className={MUTED}>{c.state === "expired" ? "Expired" : "Expires"}</dt>
        <dd>{exact(c.access_expires_at) ?? "Not known"}</dd>
        {c.capacity && (
          <>
            <dt className={MUTED}>Capacity</dt>
            <dd className={out ? WARNING : undefined}>{!out ? "Has room" : until ? `Out until ${until}` : "Out"}</dd>
          </>
        )}
      </dl>
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {canEdit &&
        (confirming ? (
          <div className="flex flex-wrap items-center gap-2">
            <span className="min-w-0 wrap-anywhere">Remove {c.name}? Work using it stops until someone signs in again.</span>
            <Button className={TAP} variant="destructive" disabled={busy} onClick={confirmRemove}>
              Remove {c.name}
            </Button>
            <Button className={TAP} variant="outline" disabled={busy} onClick={() => setConfirming(false)}>
              Keep it
            </Button>
          </div>
        ) : (
          <div className="flex flex-wrap gap-2">
            <Button className={TAP} variant={broken ? "default" : "outline"} onClick={onSignIn}>
              Sign in again
            </Button>
            <Button className={TAP} variant="outline" onClick={() => setConfirming(true)}>
              Remove
            </Button>
          </div>
        ))}
    </li>
  );
}

/** The time a sign-in has left. Whether it ran out is the API's to say: at zero the page asks. */
function TimeLeft({ until }: { until: string }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const left = Date.parse(until) - now;
  if (Number.isNaN(left)) return null;
  return <span role="timer">{left > 0 ? `${countdown(left)} left` : "Its time is up"}</span>;
}

function SignInPanel({
  workspaceId,
  flow,
  startedBy,
  onFlow,
  onEnded,
}: {
  workspaceId: string;
  flow: Flow;
  startedBy: string | null;
  onFlow: (f: Flow) => void;
  onEnded: (f: Flow) => void;
}) {
  const codeId = useId();
  const accountId = useId();
  const [code, setCode] = useState("");
  const [account, setAccount] = useState("");
  const accountOk = EMAIL.test(account.trim());
  const [submitted, setSubmitted] = useState(false);
  // Whether Claude may have the code: a failed read then no longer says that nothing was changed.
  const sent = useRef(false);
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
        const why = sent.current && e instanceof ApiError && e.reason === "credential_store" ? "The credential store is not answering." : problem(e);
        setNote(`${why} This page keeps trying.`);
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
    if (!value || !accountOk) return;
    // The code leaves the page with this request and is not kept in it.
    setCode("");
    setSubmitted(true);
    sent.current = true;
    setNote(null);
    try {
      const next = await submitCode(workspaceId, flow, value, account.trim());
      if (next.state === "pending") onFlow(next);
      else onEnded(next);
    } catch (err) {
      if (err instanceof Unauthorized) return;
      setSubmitted(false);
      sent.current = unsure(err);
      // Not known: the next poll says whether Claude is checking the code or still waits for one,
      // and until then the page asks for none.
      if (sent.current) onFlow({ ...flow, reason: null, authorize_url: undefined });
      setNote(
        sent.current
          ? `${problem(err)} It is not known whether the code was taken. This page keeps checking.`
          : `The code was not taken. ${problem(err)}`,
      );
    }
  }

  async function stop() {
    try {
      const ended = await cancel(workspaceId, flow);
      onEnded(ended);
      forgetFollowed(workspaceId, flow);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) onEnded({ ...flow, state: "failed", reason: GONE });
      else if (!(err instanceof Unauthorized))
        setNote(
          unsure(err)
            ? `${problem(err)} It is not known whether the sign-in was cancelled. This page keeps checking.`
            : `Not cancelled. ${problem(err)}`,
        );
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

  const codex = flow.provider === "codex";
  const forCode = !codex && !!flow.authorize_url && !submitted;
  // Until the Job has taken a submitted code, the API still says that it waits for one.
  const step = codex
    ? "Waiting for you to enter the code"
    : forCode
      ? "Waiting for your code"
      : submitted && flow.reason !== "storing the credential"
        ? "Checking your code with Claude"
        : signInStep(flow.reason);
  return (
    <div role="group" aria-label="Sign-in" className="flex flex-col gap-3 rounded-md border border-slate-300 p-3 dark:border-slate-600">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1">
        <p aria-live="polite" className="font-medium text-slate-900 dark:text-slate-100">
          {step}
        </p>
        <TimeLeft until={flow.expires_at} />
      </div>
      <p className={`wrap-anywhere ${MUTED}`}>
        For the sign-in named {flow.name}.{startedBy && ` ${startedBy}`}
      </p>
      {codex && flow.user_code && flow.verification_url && (
        <div className="flex items-start gap-4">
          <ol className="flex min-w-0 flex-1 list-decimal flex-col gap-2 pl-5">
            <li>
              Open{" "}
              <a href={flow.verification_url} target="_blank" rel="noreferrer" className="inline-flex min-h-11 items-center break-all underline">
                {flow.verification_url}
              </a>{" "}
              and sign in to ChatGPT.
            </li>
            <li>
              Enter this code:
              <span className="flex flex-wrap items-center gap-2">
                <code aria-label="User code" className="select-all font-mono text-2xl tracking-widest text-slate-900 dark:text-slate-100">
                  {flow.user_code}
                </code>
                <Button className={TAP} variant="outline" onClick={() => copy(flow.user_code ?? "")}>
                  {copied ? "Copied" : "Copy code"}
                </Button>
              </span>
            </li>
            <li>Come back here. This page sees the approval by itself.</li>
          </ol>
          {/* For a phone beside a desktop; on the phone itself the link is enough. */}
          <QrCode value={flow.verification_url} label="QR code of the sign-in link" className="hidden size-32 md:block" />
        </div>
      )}
      {forCode && flow.authorize_url && (
        <div className="flex items-start gap-4">
          <form onSubmit={send} className="flex min-w-0 flex-1 flex-col items-start gap-2">
            <p>
              Open{" "}
              <a href={flow.authorize_url} target="_blank" rel="noreferrer" className="inline-flex min-h-11 items-center underline">
                Claude's sign-in page
              </a>
              , approve, and paste the code it shows here.
            </p>
            {/* The only moment anyone can tell: neither the CLI nor its token says it afterwards. */}
            <p>Before you approve, check there that it is the right account, and enter it here: Claude does not tell Sortyard which one it was.</p>
            <label htmlFor={accountId} className={MUTED}>
              E-mail address of the Claude account
            </label>
            <Input
              id={accountId}
              type="text"
              inputMode="email"
              autoComplete="off"
              autoCapitalize="none"
              spellCheck={false}
              className={FIELD}
              value={account}
              onChange={(e) => setAccount(e.target.value)}
            />
            {account.trim() !== "" && !accountOk && <p className={WARNING}>Enter an e-mail address, such as name@example.com.</p>}
            <label htmlFor={codeId} className={MUTED}>
              Code from Claude
            </label>
            <Input
              id={codeId}
              type="password"
              autoComplete="off"
              spellCheck={false}
              className={FIELD}
              value={code}
              onChange={(e) => setCode(e.target.value)}
            />
            <Button className={TAP} type="submit" disabled={!code.trim() || !accountOk}>
              Submit code
            </Button>
          </form>
          <QrCode value={flow.authorize_url} label="QR code of the sign-in link" className="hidden size-32 md:block" />
        </div>
      )}
      {/* A pending Codex sign-in has a reason only while its issuer does not answer. */}
      {(note || (codex && flow.reason)) && <p className={WARNING}>{note ?? "OpenAI is not answering. This page keeps trying."}</p>}
      <div>
        <Button className={TAP} variant="outline" onClick={stop}>
          Cancel sign-in
        </Button>
      </div>
    </div>
  );
}

/** What came of the last sign-in or removal; `again` names the sign-in Start again starts. */
interface Outcome {
  ok: boolean;
  text: string;
  again?: string;
}

function outcomeOf(f: Flow): Outcome {
  if (f.state === "complete") return { ok: true, text: sentence(f.reason ?? "signed in") };
  const why = f.state === "expired" ? "It ran out of time before it was finished." : sentence(f.reason ?? "it failed");
  return { ok: false, text: `The sign-in for ${f.name} did not finish. ${why}`, again: f.name };
}

function ProviderCard({
  session,
  provider,
  credentials,
  pending,
  canEdit,
  reload,
}: {
  session: Session;
  provider: Provider;
  credentials: SubscriptionCredential[];
  /** The provider's sign-ins under way, oldest first: Codex runs one per name. */
  pending: Flow[];
  canEdit: boolean;
  reload: () => Promise<Listing | null>;
}) {
  const workspaceId = session.workspace_id;
  const [flow, setFlowState] = useState<Flow | null>(null);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [starting, setStarting] = useState(false);
  const [adding, setAdding] = useState(false);
  const [newName, setNewName] = useState("");
  const nameId = useId();
  // Rows removed here, hidden at once whatever the next read says (until the list changes).
  const [removed, setRemoved] = useState<ReadonlySet<string>>(new Set());
  useEffect(() => setRemoved(new Set()), [credentials]);
  // The one sign-in this card follows: an answer about any other (a late poll, submit or cancel
  // of one that was cancelled or replaced) changes nothing.
  const active = useRef<string | null>(null);
  const setFlow = useCallback(
    (f: Flow | null) => {
      active.current = f?.flow_id ?? null;
      setFlowState(f);
      if (f) keepFollowed(workspaceId, f);
    },
    [workspaceId],
  );
  const follow = useCallback((f: Flow) => {
    if (f.flow_id === active.current) setFlowState(f);
  }, []);

  // Opened again after the sign-in this tab followed left the list: say how it ended.
  const listed = useRef(pending);
  listed.current = pending;
  useEffect(() => {
    const id = followed(workspaceId, provider);
    if (!canEdit || id === null || listed.current.some((f) => f.flow_id === id)) return;
    let alive = true;
    const old = { provider, flow_id: id };
    // Its end needs no saying (again): the one on the page, if any, is followed in its place.
    const settle = () => {
      forgetFollowed(workspaceId, old);
      if (active.current !== null) keepFollowed(workspaceId, { provider, flow_id: active.current });
    };
    poll(workspaceId, old).then(
      (f) => {
        if (!alive || followed(workspaceId, provider) !== id) return;
        if (f.state === "complete") settle();
        else if (f.state !== "pending") setOutcome((o) => o ?? outcomeOf(f));
        else if (active.current === null) setFlow(f);
      },
      (e: unknown) => {
        if (alive && e instanceof ApiError && e.status === 404) settle();
      },
    );
    return () => {
      alive = false;
    };
  }, [workspaceId, provider, canEdit, setFlow]);

  // With none on the page, a listed one is: the one this tab followed, else the oldest. One that
  // ended here stays in a list read before its end: it is not followed again.
  const over = useRef(new Set<string>());
  useEffect(() => {
    if (active.current !== null) return;
    const live = pending.filter((f) => !over.current.has(f.flow_id));
    const id = followed(workspaceId, provider);
    const next = live.find((f) => f.flow_id === id) ?? live[0];
    if (!next) return;
    setFlow(next);
    // How this tab's own sign-in ended is still to be said when the page is opened again.
    if (id !== null) keepFollowed(workspaceId, { provider, flow_id: id });
  }, [workspaceId, provider, pending, setFlow]);

  const ended = useCallback(
    (f: Flow) => {
      if (f.flow_id !== active.current) return;
      over.current.add(f.flow_id);
      setFlow(null);
      if (f.state === "complete") forgetFollowed(workspaceId, f);
      else keepFollowed(workspaceId, f);
      setOutcome(outcomeOf(f));
      void reload();
    },
    [workspaceId, reload, setFlow],
  );

  const starter = (f: Flow | undefined): string | null =>
    !f?.started_by?.id ? null : f.started_by.id === session.actor?.id ? "You started it." : `${f.started_by.id} started it.`;

  /** Why a sign-in did not start. One already under way is in the list just read: it says whose,
   * and is the one shown, whichever others are listed. */
  async function refusedStart(e: unknown, name: string): Promise<Outcome> {
    const taken = e instanceof ApiError && e.reason === "sign_in_pending";
    if (!taken && !unsure(e)) return { ok: false, text: `The sign-in did not start. ${problem(e)}`, again: name };
    const list = await reload();
    const live = list?.pending?.find((f) => f.provider === provider && (f.name === name || provider === "claude"));
    if (live && live.flow_id !== active.current) setFlow(live);
    if (taken || live) {
      const said =
        provider === "codex" || live?.name === name
          ? "A sign-in for that name is already under way."
          : live
            ? `A sign-in to ${TITLE[provider]} is already under way, for ${live.name}. One runs at a time.`
            : `A sign-in to ${TITLE[provider]} is still running or stopping. One runs at a time: try again in a minute.`;
      return { ok: false, text: [said, starter(live)].filter(Boolean).join(" ") };
    }
    return { ok: false, text: `${problem(e)} It is not known whether the sign-in started.`, again: name };
  }

  // What a tap on Sign in again leads to is below the rows, on a phone often off the screen.
  const below = useRef<HTMLDivElement>(null);
  const tapped = useRef(false);
  const flowId = flow?.flow_id;
  useEffect(() => {
    if (!tapped.current || (!flowId && !outcome)) return;
    tapped.current = false;
    below.current?.scrollIntoView?.({ block: "center" });
  }, [flowId, outcome]);

  async function begin(name: string) {
    tapped.current = true;
    setStarting(true);
    setOutcome(null);
    try {
      const f = await start(workspaceId, provider, name);
      setAdding(false);
      setNewName("");
      setOutcome(null);
      setFlow(f);
    } catch (e) {
      if (!(e instanceof Unauthorized)) setOutcome(await refusedStart(e, name));
    } finally {
      setStarting(false);
    }
  }

  const shown = credentials.filter((c) => !removed.has(c.name));
  const missing = shown.length === 0;
  const slug = slugifyCredentialName(newName);
  const taken = slug !== "" && shown.some((c) => c.name === slug);
  const nameOk = slug !== "" && !taken;
  // Codex runs one sign-in per name, so another name's on the page does not stand in the way of
  // starting this one again. Claude runs one at a time.
  const again = outcome?.again;
  const canStartAgain = canEdit && again !== undefined && (!flow || (provider === "codex" && flow.name !== again));
  return (
    <Card role="region" aria-label={TITLE[provider]}>
      <CardHeader className="flex-row flex-wrap items-center justify-between gap-3">
        <CardTitle>{TITLE[provider]}</CardTitle>
        {missing && <Badge>Not signed in</Badge>}
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        {!missing && (
          <ul className="flex flex-col gap-2">
            {shown.map((c) => (
              <CredentialRow
                key={c.name}
                provider={provider}
                credential={c}
                canEdit={canEdit && !flow && !starting}
                onSignIn={() => void begin(c.name)}
                onRemove={async () => {
                  try {
                    await remove(workspaceId, provider, c.name, c.revision);
                  } catch (e) {
                    // A 404: someone else removed it already.
                    if (!(e instanceof ApiError && e.status === 404)) {
                      if (unsure(e) || (e instanceof ApiError && e.status === 409)) void reload();
                      throw e;
                    }
                  }
                  setRemoved((r) => new Set(r).add(c.name));
                  setOutcome({ ok: true, text: `Removed ${c.name}.` });
                  await reload();
                }}
              />
            ))}
          </ul>
        )}
        <div ref={below} className="flex flex-col gap-3 empty:hidden">
          {outcome && (
            <Alert role={outcome.ok ? "status" : "alert"} variant={outcome.ok ? "default" : "destructive"}>
              <AlertDescription className="flex flex-col items-start gap-2">
                <span className="max-w-full wrap-anywhere">{outcome.text}</span>
                {canStartAgain && (
                  <Button className={TAP} disabled={starting} onClick={() => void begin(again)}>
                    Start again
                  </Button>
                )}
              </AlertDescription>
            </Alert>
          )}
          {canEdit && flow && (
            <SignInPanel
              key={flow.flow_id}
              workspaceId={workspaceId}
              flow={flow}
              startedBy={starter(pending.find((f) => f.flow_id === flow.flow_id))}
              onFlow={follow}
              onEnded={ended}
            />
          )}
        </div>
        {canEdit &&
          !flow &&
          (missing ? (
            <div>
              <Button className={TAP} disabled={starting} onClick={() => void begin(DEFAULT_NAME)}>
                {starting ? "Starting…" : `Sign in to ${TITLE[provider]}`}
              </Button>
            </div>
          ) : adding ? (
            <form
              className="flex flex-wrap items-end gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                if (nameOk) void begin(slug);
              }}
            >
              <span className="flex w-full flex-col gap-1 md:w-auto">
                <label htmlFor={nameId} className={MUTED}>
                  Name of the new sign-in
                </label>
                <Input id={nameId} className={FIELD} value={newName} onChange={(e) => setNewName(e.target.value)} />
              </span>
              <Button className={TAP} type="submit" disabled={!nameOk || starting}>
                {starting ? "Starting…" : "Sign in"}
              </Button>
              <Button className={TAP} variant="outline" onClick={() => setAdding(false)}>
                Back
              </Button>
              {newName && slug === "" && (
                <span className={`w-full ${WARNING}`}>That name has no letters or digits. Type a name with at least one.</span>
              )}
              {taken && <span className={`w-full wrap-anywhere ${WARNING}`}>A sign-in named {slug} already exists. Pick another name.</span>}
              {slug !== "" && slug !== newName && <span className={`w-full wrap-anywhere ${MUTED}`}>Will be stored as: {slug}</span>}
            </form>
          ) : (
            <div>
              <Button className={TAP} variant="outline" disabled={starting} onClick={() => setAdding(true)}>
                Add a sign-in
              </Button>
            </div>
          ))}
      </CardContent>
    </Card>
  );
}

function ReadFailed({ children, onRetry }: { children: ReactNode; onRetry: () => void }) {
  return (
    <Alert variant="destructive">
      <AlertDescription className="flex flex-col items-start gap-2">
        <span className="max-w-full wrap-anywhere">{children}</span>
        <Button className={TAP} variant="outline" onClick={onRetry}>
          Retry
        </Button>
      </AlertDescription>
    </Alert>
  );
}

export function Subscriptions({ session }: { session: Session }) {
  const workspaceId = session.workspace_id;
  const [data, setData] = useState<Listing | null>(null);
  const [error, setError] = useState<string | null>(null);
  const generation = useRef(0);

  /** Reads the list again and answers it; null when it could not be read. */
  const reload = useCallback(async (): Promise<Listing | null> => {
    const gen = ++generation.current;
    try {
      const next = await listing(workspaceId);
      if (gen === generation.current) {
        setData(next);
        setError(null);
      }
      return next;
    } catch (e) {
      if (gen === generation.current && !(e instanceof Unauthorized))
        setError(e instanceof ApiError && e.status === 403 ? "Your role does not read them." : problem(e));
      return null;
    }
  }, [workspaceId]);

  useEffect(() => {
    void reload();
  }, [reload]);

  if (!data)
    return error ? (
      <ReadFailed onRetry={() => void reload()}>The subscriptions could not be read. {error}</ReadFailed>
    ) : (
      <p role="status" className={`text-sm ${MUTED}`}>
        Loading subscriptions…
      </p>
    );
  // Sign-ins and removals are for whoever may write the workspace's credentials (SY-DEC-033);
  // the API refuses anyone else.
  const canEdit = data.pending !== null && session.project_id === null;
  return (
    <div className="flex min-w-0 flex-col gap-4">
      {error && <ReadFailed onRetry={() => void reload()}>The subscriptions could not be read again. {error}</ReadFailed>}
      {!canEdit && (
        <p className={`text-sm ${MUTED}`}>
          {session.project_id !== null ? "Subscriptions are shared by the workspace." : SUBSCRIPTION_REFUSALS.role}
        </p>
      )}
      {data.items.every((s) => s.credentials.length === 0) && (
        <p className="text-sm">No subscription is signed in. Jobs cannot run on a subscription until one is.</p>
      )}
      {data.items.map((s) => (
        <ProviderCard
          key={s.provider}
          session={session}
          provider={s.provider}
          credentials={s.credentials}
          pending={(data.pending ?? []).filter((f) => f.provider === s.provider && f.state === "pending")}
          canEdit={canEdit}
          reload={reload}
        />
      ))}
    </div>
  );
}
