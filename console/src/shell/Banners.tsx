import { useEffect, useState, type ReactNode } from "react";
import { Time } from "../components/ui/time";
import { cn } from "../lib";
import type { Subscription } from "../settings/subscriptions-api";
import { exactTime } from "../words";
import type { Drain } from "./frame-reads";
import type { Session } from "./session";

/** How long before a session's end the console says so. */
export const EXPIRING_MS = 15 * 60_000;

const PROVIDER = { claude: "Claude", codex: "Codex" };

function Banner({ red = false, children }: { red?: boolean; children: ReactNode }) {
  return (
    <p
      className={cn(
        "border-b px-3 py-2 text-sm break-words md:px-6",
        red
          ? "border-red-800 bg-red-700 text-white"
          : "border-amber-300 bg-amber-50 text-amber-900 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-100",
      )}
    >
      {children}
    </p>
  );
}

/** What a person must know on every screen. A read that has not answered shows nothing. */
export function Banners({ session, drain, subscriptions, onSubscriptions }: {
  session: Session;
  drain: Drain | null;
  subscriptions: Subscription[] | null;
  /** Opens Settings > Subscriptions; absent for a person who is not offered it. */
  onSubscriptions?: () => void;
}) {
  const ends = Date.parse(session.expires_at);
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30_000);
    return () => clearInterval(timer);
  }, []);
  const stopped = (subscriptions ?? []).flatMap((s) =>
    s.credentials
      .filter((c) => c.state === "expired" || c.state === "refresh-failed")
      .map((c) => ({ key: `${s.kind}/${c.name}`, text: `The ${PROVIDER[s.provider] ?? s.provider} subscription "${c.name}" ${c.state === "expired" ? "has expired." : "could not be refreshed."}` })),
  );
  return (
    <div aria-live="polite">
      {session.on_behalf_of && <Banner red>{`Break-glass session as ${session.role}, for ${session.on_behalf_of.id}`}</Banner>}
      {/* NaN (an end that cannot be read) compares false: nothing is claimed. */}
      {ends - now <= EXPIRING_MS && <Banner>{`Your session ends at ${exactTime(new Date(ends))}. Sign in again to go on after that.`}</Banner>}
      {drain?.drained === true && (
        <Banner>
          Sortyard is drained: running work finishes and no new work starts.
          {drain.reason && ` Reason: ${drain.reason}`}
          {drain.started_at && <> (<Time at={drain.started_at} />)</>}
        </Banner>
      )}
      {stopped.map((s) => (
        <Banner key={s.key}>
          {s.text}
          {onSubscriptions && (
            <button onClick={onSubscriptions} className="-my-2 ml-1 min-h-11 px-1 underline">
              Open Subscriptions
            </button>
          )}
        </Banner>
      ))}
    </div>
  );
}
