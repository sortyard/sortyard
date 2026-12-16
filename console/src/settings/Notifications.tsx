import { useCallback, useEffect, useState } from "react";
import { ApiError, type Session } from "../shell/session";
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
      <button type="submit" className="rounded border px-2 py-1 text-sm">
        Sign in again
      </button>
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
        <span data-testid="state" className="rounded bg-slate-100 px-1.5 text-xs dark:bg-slate-700">
          {b.state}
        </span>
        {deliveryOnly && <span className="text-xs text-slate-600 dark:text-slate-300">delivery-only</span>}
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
        <p role="alert" className="text-sm">{NO_STEP_UP}</p>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          {stepUp === "required" && (
            <>
              <span role="alert" className="text-sm">{STEP_UP}</span>
              <SignInAgain />
            </>
          )}
          {b.state === "proven" && stepUp === undefined && (
            <button onClick={onAccept} className="rounded border px-2 py-1 text-sm">
              Accept
            </button>
          )}
          {b.state !== "revoked" && stepUp === undefined && (
            <button onClick={onRemove} className="rounded border px-2 py-1 text-sm">
              Remove
            </button>
          )}
        </div>
      )}
    </li>
  );
}

export function Notifications({ session }: { session: Session }) {
  const ws = session.workspace_id;
  const principal = session.actor?.id ?? "";
  const [channels, setChannels] = useState<NotifyChannels | null>(null);
  const [bindings, setBindings] = useState<NotifyBinding[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [addresses, setAddresses] = useState<Record<string, string>>({});
  const [stepUp, setStepUp] = useState<Record<string, "unavailable" | "required">>({});
  const [prefs, setPrefs] = useState<Record<EventKind, string[]>>({ escalation: [], decision: [] });
  const [saved, setSaved] = useState(false);

  const load = useCallback(async () => {
    try {
      const [c, b] = await Promise.all([listNotifyChannels(ws), listAddressBindings(ws)]);
      setChannels(c);
      setBindings(b);
    } catch (e) {
      setError(errorText(e));
    }
  }, [ws]);

  useEffect(() => {
    void load();
    if (principal)
      getNotifyPreferences(ws, principal).then(
        (p) => setPrefs({ escalation: p.escalation ?? [], decision: p.decision ?? [] }),
        () => undefined,
      );
  }, [load, ws, principal]);

  const upsert = (b: NotifyBinding) => setBindings((all) => [...all.filter((x) => x.id !== b.id), b]);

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
      setBindings((all) => all.filter((x) => x.id !== b.id));
    } catch (e) {
      setError(errorText(e));
    }
  }

  async function save() {
    setSaved(false);
    setError(null);
    try {
      const p = await setNotifyPreferences(ws, principal, { escalation: prefs.escalation, decision: prefs.decision });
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
    return error ? <p role="alert">{error}</p> : <p role="status">Loading…</p>;
  const enabled = channels.enabled.filter((c) => !channels.draining.includes(c));
  const shown = bindings.filter((b) => b.state !== "revoked");

  return (
    <div className="flex flex-col gap-4">
      <h2 className="text-lg font-semibold">Notifications</h2>
      {error && <p role="alert" className="text-sm text-red-600 dark:text-red-400">{error}</p>}
      <section aria-label="Channels" className="flex flex-col gap-2">
        <h3 className="font-medium">Channels</h3>
        <ul className="flex flex-col gap-2">
          {enabled.map((c) => (
            <li key={c} data-testid={`channel-${c}`} className="flex flex-wrap items-center gap-2">
              <span className="w-24">{label(c)}</span>
              {ADDRESS_HINT[c] && (
                <input
                  aria-label={ADDRESS_HINT[c]}
                  value={addresses[c] ?? ""}
                  onChange={(e) => setAddresses((a) => ({ ...a, [c]: e.target.value }))}
                  className="rounded border border-slate-300 px-2 py-1 text-sm dark:border-slate-600 dark:bg-slate-800"
                />
              )}
              <button onClick={() => void bind(c)} className="rounded border px-2 py-1 text-sm">
                Bind {label(c)}
              </button>
            </li>
          ))}
          {channels.draining.map((c) => (
            <li key={c} data-testid={`channel-${c}`} className="flex items-center gap-2 text-slate-500">
              <span className="w-24">{label(c)}</span>
              <span>Out of service</span>
            </li>
          ))}
        </ul>
      </section>
      <section aria-label="Bindings" className="flex flex-col gap-2">
        <h3 className="font-medium">Your addresses</h3>
        {shown.length === 0 ? (
          <p className="text-sm">No addresses yet.</p>
        ) : (
          <ul className="flex flex-col gap-2">
            {shown.map((b) => (
              <BindingRow key={b.id} b={b} stepUp={stepUp[b.id]} onAccept={() => void accept(b)} onRemove={() => void remove(b)} />
            ))}
          </ul>
        )}
      </section>
      <section aria-label="Preferences" className="flex flex-col gap-2">
        <h3 className="font-medium">What reaches you where</h3>
        <table className="text-sm">
          <thead>
            <tr>
              <th className="text-left">Event</th>
              {enabled.map((c) => (
                <th key={c}>{label(c)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {EVENT_KINDS.map((k) => (
              <tr key={k}>
                <td>{k}</td>
                {enabled.map((c) => (
                  <td key={c} className="text-center">
                    <input
                      type="checkbox"
                      aria-label={`${label(c)} for ${k}`}
                      checked={prefs[k].includes(c)}
                      onChange={(e) => toggle(k, c, e.target.checked)}
                    />
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
        <div className="flex items-center gap-2">
          <button onClick={() => void save()} className="rounded border px-2 py-1 text-sm">
            Save preferences
          </button>
          {saved && <span role="status">Saved.</span>}
        </div>
      </section>
    </div>
  );
}

/** The console route notify/<notification id>: a bind link opened from a notification. */
export function NotifyLink({ session, notificationId }: { session: Session; notificationId: string }) {
  const [state, setState] = useState<{ binding?: NotifyBinding; notFound?: boolean; error?: string }>({});
  useEffect(() => {
    let live = true;
    redeemBindingLink(session.workspace_id, notificationId).then(
      (b) => live && setState({ binding: b }),
      (e) => {
        if (!live) return;
        if (e instanceof ApiError && e.status === 404) setState({ notFound: true });
        else setState({ error: errorText(e) });
      },
    );
    return () => {
      live = false;
    };
  }, [session.workspace_id, notificationId]);
  return (
    <div className="flex flex-col gap-2">
      <h1 className="text-xl font-semibold">Notification address</h1>
      {state.binding ? (
        <p role="status">
          Your {label(state.binding.channel)} address{state.binding.address ? ` ${state.binding.address}` : ""} is{" "}
          <span data-testid="state">{state.binding.state}</span>.
        </p>
      ) : state.notFound ? (
        <p role="alert">That link was not found. It may have expired or been used already.</p>
      ) : state.error ? (
        <p role="alert">{state.error}</p>
      ) : (
        <p role="status">Loading…</p>
      )}
    </div>
  );
}
