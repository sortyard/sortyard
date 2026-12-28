import { useCallback, useEffect, useRef, useState } from "react";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Badge } from "../components/ui/badge";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { Input } from "../components/ui/input";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../components/ui/table";
import { ApiError, getEpoch, type Session } from "../shell/session";
import {
  EVENT_KINDS,
  acceptAddressBinding,
  getNotifyPreferences,
  listAddressBindings,
  listNotifyChannels,
  redeemBindingLink,
  removeAddressBinding,
  setNotifyPreferences,
  startAddressBinding,
  subscribeWebPush,
  type EventKind,
  type NotifyBinding,
  type NotifyChannels,
} from "./notify-api";

// Settings › Notifications (SY-DEC-042 Build entry 9): the person's channels, their bindings and
// which events reach which channel. A fixed, hand-built screen on the Notify operations.

const LABELS: Record<string, string> = { email: "Email", slack: "Slack", telegram: "Telegram", webpush: "Web Push" };
const label = (c: string) => LABELS[c] ?? c;
const ADDRESS_HINT: Record<string, string> = {
  email: "Email address",
  slack: "Slack address (team id/user id)",
};
const NO_STEP_UP = "This deployment has no step-up configured, so this binding cannot be accepted.";
const STEP_UP = "Accepting this binding needs a fresh sign-in.";

const errorText = (e: unknown) =>
  e instanceof ApiError ? (e.detail ?? `The request failed (${e.status}).`) : "Sortyard is unavailable.";

function SignInAgain() {
  return (
    <form method="post" action="/v1/auth/start" className="inline">
      <Button type="submit" variant="outline" size="sm">
        Sign in again
      </Button>
    </form>
  );
}

function BindingRow({
  b,
  onAccept,
  onRemove,
  stepUp,
}: {
  b: NotifyBinding;
  onAccept: () => void;
  onRemove: () => void;
  stepUp: "unavailable" | "required" | undefined;
}) {
  const where =
    b.channel === "telegram" && b.state !== "pending"
      ? `${b.address ?? ""}${b.vendor_name ? ` (${b.vendor_name})` : ""}`
      : (b.address ?? "");
  const deliveryOnly = b.state === "live" && !b.acting_identity_id;
  return (
    <li data-testid={`binding-${b.id}`} className="flex flex-col gap-1 rounded border border-slate-200 p-2 dark:border-slate-700">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium">{label(b.channel)}</span>
        {where && <span className="break-all">{where}</span>}
        <Badge data-testid="state" variant={b.state === "failing" ? "destructive" : "default"}>
          {b.state}
        </Badge>
        {deliveryOnly && <Badge variant="outline">delivery-only</Badge>}
      </div>
      {b.state === "pending" && b.link && (
        <p className="text-sm">
          Open <a href={b.link} target="_blank" rel="noreferrer" className="underline">{b.link}</a> in Telegram to confirm.
        </p>
      )}
      {b.state === "pending" && !b.link && b.channel !== "telegram" && b.channel !== "webpush" && (
        <p className="text-sm">A confirmation was sent to {b.address}.</p>
      )}
      {stepUp === "unavailable" ? (
        <Alert>
          <AlertDescription>{NO_STEP_UP}</AlertDescription>
        </Alert>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {stepUp === "required" && (
            <>
              <Alert className="w-auto py-1">
                <AlertDescription>{STEP_UP}</AlertDescription>
              </Alert>
              <SignInAgain />
            </>
          )}
          {b.state === "proven" && stepUp === undefined && (
            <Button onClick={onAccept} size="sm">
              Accept
            </Button>
          )}
          {b.state !== "revoked" && stepUp === undefined && (
            <Button onClick={onRemove} variant="outline" size="sm">
              Remove
            </Button>
          )}
        </div>
      )}
    </li>
  );
}

type PrefsState = "loading" | "ready" | "failed";

export function Notifications({ session }: { session: Session }) {
  const ws = session.workspace_id;
  const principal = session.actor?.id ?? "";
  const [channels, setChannels] = useState<NotifyChannels | null>(null);
  const [bindings, setBindings] = useState<NotifyBinding[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [addresses, setAddresses] = useState<Record<string, string>>({});
  const [stepUp, setStepUp] = useState<Record<string, "unavailable" | "required">>({});
  const [prefs, setPrefs] = useState<Record<EventKind, string[]>>({ escalation: [], decision: [] });
  // The matrix is writable only once the stored preferences have loaded: a save is a full replace,
  // so saving over defaults would erase opt-ins the person never saw.
  const [prefsState, setPrefsState] = useState<PrefsState>("loading");
  const [saved, setSaved] = useState(false);

  // Only the signed-in principal's own bindings: an owner's or admin's answer also carries others'.
  const mine = useCallback((all: NotifyBinding[]) => all.filter((b) => b.principal_id === principal), [principal]);

  // Every change to the list (a re-read starting, a bind, an accept, a remove) bumps this. A re-read
  // applies its snapshot only when nothing changed the list since it was sent: a snapshot taken
  // before a bind would drop the new binding and its Telegram link (only the start answer carries
  // it), and one taken before an accept or remove would show the old state. A re-read overtaken by
  // a local change reads again; one overtaken by a newer re-read leaves the answer to that one.
  const listVersion = useRef(0);
  const reads = useRef(0);
  const changeBindings = useCallback((f: (all: NotifyBinding[]) => NotifyBinding[]) => {
    listVersion.current++;
    setBindings(f);
  }, []);

  // A re-read keeps what only a start answer carries (the Telegram deep link).
  const refreshBindings = useCallback(async () => {
    const read = ++reads.current;
    for (;;) {
      const version = ++listVersion.current;
      const b = mine(await listAddressBindings(ws));
      if (read !== reads.current) return; // a newer re-read applies its own answer
      if (version !== listVersion.current) continue; // changed locally meanwhile: read again
      setBindings((prev) => b.map((x) => {
        const old = prev.find((p) => p.id === x.id);
        return old?.link && !x.link ? { ...x, link: old.link } : x;
      }));
      return;
    }
  }, [ws, mine]);

  const load = useCallback(async () => {
    try {
      const [c] = await Promise.all([listNotifyChannels(ws), refreshBindings()]);
      setChannels(c);
    } catch (e) {
      setError(errorText(e));
    }
  }, [ws, refreshBindings]);

  const loadPrefs = useCallback(() => {
    if (!principal) {
      setPrefsState("failed");
      return;
    }
    setPrefsState("loading");
    getNotifyPreferences(ws, principal).then(
      (p) => {
        setPrefs({ escalation: p.escalation ?? [], decision: p.decision ?? [] });
        setPrefsState("ready");
      },
      () => setPrefsState("failed"),
    );
  }, [ws, principal]);

  useEffect(() => {
    void load();
    loadPrefs();
  }, [load, loadPrefs]);

  // Confirming happens elsewhere (Telegram, Slack, a mail): coming back to the page re-reads the bindings.
  useEffect(() => {
    const onReturn = () => {
      if (document.visibilityState === "visible") refreshBindings().catch(() => undefined);
    };
    window.addEventListener("focus", onReturn);
    document.addEventListener("visibilitychange", onReturn);
    return () => {
      window.removeEventListener("focus", onReturn);
      document.removeEventListener("visibilitychange", onReturn);
    };
  }, [refreshBindings]);

  const upsert = (b: NotifyBinding) => changeBindings((all) => [...all.filter((x) => x.id !== b.id), b]);

  async function bind(channel: string) {
    setError(null);
    try {
      if (channel === "webpush") {
        const key = channels?.webpush_vapid_public_key;
        if (!key) throw new Error("no key");
        const sub = await subscribeWebPush(key);
        upsert(await startAddressBinding(ws, channel, sub.endpoint, { p256dh: sub.p256dh, auth: sub.auth }));
      } else if (channel === "telegram") {
        upsert(await startAddressBinding(ws, channel));
      } else {
        const address = (addresses[channel] ?? "").trim();
        if (!address) return;
        upsert(await startAddressBinding(ws, channel, address));
        setAddresses((a) => ({ ...a, [channel]: "" }));
      }
    } catch (e) {
      setError(e instanceof ApiError || !(e instanceof Error) ? errorText(e) : "This browser could not subscribe to push.");
    }
  }

  async function check() {
    setError(null);
    try {
      await refreshBindings();
    } catch (e) {
      setError(errorText(e));
    }
  }

  async function accept(b: NotifyBinding) {
    setError(null);
    try {
      upsert(await acceptAddressBinding(ws, b.id));
    } catch (e) {
      if (e instanceof ApiError && e.status === 403 && e.reason === "step_up_unavailable")
        setStepUp((s) => ({ ...s, [b.id]: "unavailable" }));
      else if (e instanceof ApiError && e.status === 401 && e.reason === "step_up_required")
        setStepUp((s) => ({ ...s, [b.id]: "required" }));
      else setError(errorText(e));
    }
  }

  async function remove(b: NotifyBinding) {
    setError(null);
    try {
      await removeAddressBinding(ws, b.id);
      changeBindings((all) => all.map((x) => (x.id === b.id ? { ...x, state: "revoked", link: undefined } : x)));
    } catch (e) {
      setError(errorText(e));
    }
  }

  const enabled = channels ? channels.enabled.filter((c) => !channels.draining.includes(c)) : [];

  async function save() {
    if (prefsState !== "ready") return;
    setSaved(false);
    setError(null);
    // Only the choices the matrix shows: an opt-in kept for a channel since drained is refused.
    const only = (l: string[]) => l.filter((c) => enabled.includes(c));
    try {
      const p = await setNotifyPreferences(ws, principal, { escalation: only(prefs.escalation), decision: only(prefs.decision) });
      setPrefs({ escalation: p.escalation, decision: p.decision });
      setSaved(true);
    } catch (e) {
      setError(errorText(e));
    }
  }

  const toggle = (kind: EventKind, channel: string, on: boolean) => {
    setSaved(false);
    setPrefs((p) => ({ ...p, [kind]: on ? [...p[kind].filter((c) => c !== channel), channel] : p[kind].filter((c) => c !== channel) }));
  };

  if (!channels)
    return error ? (
      <Alert variant="destructive">
        <AlertDescription>{error}</AlertDescription>
      </Alert>
    ) : (
      <p role="status">Loading…</p>
    );
  const shown = bindings.filter((b) => b.state !== "revoked");
  const revoked = bindings.filter((b) => b.state === "revoked");
  const writable = prefsState === "ready";

  return (
    <div className="flex flex-col gap-4">
      <h2 className="text-lg font-semibold">Notifications</h2>
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      <Card>
        <section aria-label="Channels">
          <CardHeader>
            <CardTitle>Channels</CardTitle>
          </CardHeader>
          <CardContent>
            <ul className="flex flex-col gap-2">
              {enabled.map((c) => (
                <li key={c} data-testid={`channel-${c}`} className="flex flex-wrap items-center gap-2">
                  <span className="w-24">{label(c)}</span>
                  {ADDRESS_HINT[c] && (
                    <Input
                      aria-label={ADDRESS_HINT[c]}
                      value={addresses[c] ?? ""}
                      onChange={(e) => setAddresses((a) => ({ ...a, [c]: e.target.value }))}
                      className="w-auto"
                    />
                  )}
                  <Button variant="outline" size="sm" onClick={() => void bind(c)}>
                    Bind {label(c)}
                  </Button>
                </li>
              ))}
              {channels.draining.map((c) => (
                <li key={c} data-testid={`channel-${c}`} className="flex items-center gap-2 text-slate-500">
                  <span className="w-24">{label(c)}</span>
                  <Badge variant="outline">Out of service</Badge>
                </li>
              ))}
            </ul>
          </CardContent>
        </section>
      </Card>
      <Card>
        <section aria-label="Bindings">
          <CardHeader>
            <CardTitle>Your addresses</CardTitle>
          </CardHeader>
          <CardContent className="flex flex-col gap-2">
            {shown.length === 0 ? (
              <p className="text-sm">No addresses yet.</p>
            ) : (
              <ul className="flex flex-col gap-2">
                {shown.map((b) => (
                  <BindingRow key={b.id} b={b} stepUp={stepUp[b.id]} onAccept={() => void accept(b)} onRemove={() => void remove(b)} />
                ))}
              </ul>
            )}
            {shown.some((b) => b.state === "pending") && (
              <div>
                <Button variant="outline" size="sm" onClick={() => void check()}>
                  Check confirmation
                </Button>
              </div>
            )}
            {revoked.length > 0 && (
              <>
                <h4 className="text-sm font-medium">Removed</h4>
                <ul className="flex flex-col gap-1">
                  {revoked.map((b) => (
                    <li key={b.id} data-testid={`revoked-${b.id}`} className="flex flex-wrap items-center gap-2 text-sm text-slate-500">
                      <span>{label(b.channel)}</span>
                      {b.address && <span className="break-all">{b.address}</span>}
                      <Badge variant="outline">revoked</Badge>
                    </li>
                  ))}
                </ul>
              </>
            )}
          </CardContent>
        </section>
      </Card>
      <Card>
        <section aria-label="Preferences">
          <CardHeader>
            <CardTitle>What reaches you where</CardTitle>
          </CardHeader>
          <CardContent className="flex flex-col gap-2">
            {prefsState === "loading" && <p role="status">Loading your choices…</p>}
            {prefsState === "failed" && (
              <Alert variant="destructive">
                <AlertDescription className="flex items-center gap-2">
                  Your choices could not be read, so they cannot be changed now.
                  <Button variant="outline" size="sm" onClick={loadPrefs}>
                    Try again
                  </Button>
                </AlertDescription>
              </Alert>
            )}
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Event</TableHead>
                  {enabled.map((c) => (
                    <TableHead key={c}>{label(c)}</TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {EVENT_KINDS.map((k) => (
                  <TableRow key={k}>
                    <TableCell>{k}</TableCell>
                    {enabled.map((c) => (
                      <TableCell key={c} className="text-center">
                        <input
                          type="checkbox"
                          aria-label={`${label(c)} for ${k}`}
                          disabled={!writable}
                          checked={prefs[k].includes(c)}
                          onChange={(e) => toggle(k, c, e.target.checked)}
                        />
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            <div className="flex items-center gap-2">
              <Button size="sm" disabled={!writable} onClick={() => void save()}>
                Save preferences
              </Button>
              {saved && <span role="status">Saved.</span>}
            </div>
          </CardContent>
        </section>
      </Card>
    </div>
  );
}

// A link is single-use: one redemption request per link, shared across remounts, so a person who
// confirms, leaves the page and comes back is not told that the link was used.
// Shared only within one sign-in: the cache is keyed by the signed-in principal and dropped
// whenever the session epoch moves (every sign-in, sign-out and rejected session), so a later
// sign-in never sees an earlier one's answer.
const redemptions = new Map<string, Promise<NotifyBinding>>();
let redemptionsEpoch = getEpoch();
function redeemOnce(session: Session, notificationId: string): Promise<NotifyBinding> {
  const epoch = getEpoch();
  if (epoch !== redemptionsEpoch) {
    redemptions.clear();
    redemptionsEpoch = epoch;
  }
  const key = JSON.stringify([session.workspace_id, session.actor?.kind ?? "", session.actor?.id ?? "", notificationId]);
  let p = redemptions.get(key);
  if (!p) {
    p = redeemBindingLink(session.workspace_id, notificationId);
    redemptions.set(key, p);
    // A failure that is not final (not 404) may be retried by opening the link again.
    p.catch((e) => {
      if (!(e instanceof ApiError && e.status === 404) && redemptions.get(key) === p) redemptions.delete(key);
    });
  }
  return p;
}

/** The console route notify/<notification id>: a bind link opened from a notification. Opening it
 * changes nothing: the link is redeemed when the person confirms. */
export function NotifyLink({ session, notificationId }: { session: Session; notificationId: string }) {
  const [state, setState] = useState<{ sending?: boolean; binding?: NotifyBinding; notFound?: boolean; error?: string }>({});
  function confirm() {
    const epoch = getEpoch();
    setState({ sending: true });
    redeemOnce(session, notificationId).then(
      (b) => getEpoch() === epoch && setState({ binding: b }),
      (e) => {
        if (getEpoch() !== epoch) return;
        if (e instanceof ApiError && e.status === 404) setState({ notFound: true });
        else setState({ error: errorText(e) });
      },
    );
  }
  return (
    <div className="flex flex-col gap-2">
      <h1 className="text-xl font-semibold">Notification address</h1>
      {state.binding ? (
        <p role="status">
          Your {label(state.binding.channel)} address{state.binding.address ? ` ${state.binding.address}` : ""} is{" "}
          <Badge data-testid="state">{state.binding.state}</Badge>.
        </p>
      ) : state.notFound ? (
        <Alert>
          <AlertDescription>That link was not found. It may have expired or been used already.</AlertDescription>
        </Alert>
      ) : (
        <>
          <p>Confirm that Sortyard may send your notifications to the address this link came to. The link works once.</p>
          {state.error && (
            <Alert variant="destructive">
              <AlertDescription>{state.error}</AlertDescription>
            </Alert>
          )}
          <div>
            <Button className="h-11" disabled={state.sending} onClick={confirm}>
              {state.sending ? "Confirming…" : "Confirm this address"}
            </Button>
          </div>
        </>
      )}
    </div>
  );
}

/** For tests: forget the redemptions made so far. */
export function resetRedemptions() {
  redemptions.clear();
}
