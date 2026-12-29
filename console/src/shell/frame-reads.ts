// What the frame shows of the workspace around every screen: whether the workspace is drained (how
// many asks wait is in ../inbox/asks.ts), and the subscriptions that stopped working. Each read stands alone: until it
// answers, and after it fails, its element is left out (never a zero that may be wrong), and it is
// read again quietly: when an event says something changed, and every minute.
import { useEffect, useRef, useState } from "react";
import type { Subscription } from "../settings/subscriptions-api";
import { ApiError, Unauthorized, apiGet, followEvents } from "./session";

export const REFRESH_MS = 60_000;
/** The least time between two refreshes that events ask for: a busy workspace has many a second. */
const EVENTS_MS = 10_000;
const RECONNECT_MS = 5_000;

const ws = (workspaceId: string) => `/v1/workspaces/${encodeURIComponent(workspaceId)}`;

export interface Drain {
  drained: boolean;
  started_at?: string;
  reason?: string;
}

/** Counts up each time the frame should read again, only while the page is visible and the frame
 * reads at all (`on`). */
export function useRefresh(workspaceId: string, on: boolean): number {
  const [tick, setTick] = useState(0);
  useEffect(() => {
    if (!on) return;
    let last = Date.now();
    let soon: ReturnType<typeof setTimeout> | undefined;
    let again: ReturnType<typeof setTimeout> | undefined;
    let stream: AbortController | null = null;
    const refresh = () => {
      clearTimeout(soon);
      soon = undefined;
      last = Date.now();
      setTick((n) => n + 1);
    };
    const onEvent = () => {
      soon ??= setTimeout(refresh, Math.max(1_000, last + EVENTS_MS - Date.now()));
    };
    const follow = () => {
      const ctl = (stream = new AbortController());
      const lost = (e?: unknown) => {
        if (ctl.signal.aborted) return;
        stream = null;
        // Signed out, or refused (a caller of one project may not follow events): the minute's
        // refresh does without. Any other end is a lost stream, opened again.
        if (e instanceof Unauthorized || (e instanceof ApiError && e.status < 500)) return;
        again = setTimeout(follow, RECONNECT_MS + Math.random() * RECONNECT_MS);
      };
      followEvents(workspaceId, onEvent, ctl.signal).then(() => lost(), lost);
    };
    const stop = () => {
      stream?.abort();
      stream = null;
      clearTimeout(soon);
      soon = undefined;
      clearTimeout(again);
    };
    const onVisible = () => {
      stop();
      if (document.visibilityState !== "visible") return;
      if (Date.now() - last >= EVENTS_MS) refresh();
      follow();
    };
    if (document.visibilityState === "visible") follow();
    const timer = setInterval(() => {
      if (document.visibilityState === "visible") refresh();
    }, REFRESH_MS);
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      stop();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [workspaceId, on]);
  return tick;
}

type Settled<T> = { value: T } | { error: unknown } | null;

/** Makes a read, and makes it again on each new `turn`, one at a time: a read under way settles
 * first and is then made once more, so refreshes that come faster than the answers never lose one.
 * With no read (null) it settles as null, and an answer still on its way is dropped, as it is when
 * `key` (whose read it is) changes. */
export function useRead<T>(read: (() => Promise<T>) | null, key: string, turn: unknown, settle: (r: Settled<T>) => void): void {
  const latest = useRef({ read, settle });
  latest.current = { read, settle };
  const underWay = useRef<{ again: boolean } | null>(null);
  useEffect(
    () => () => {
      underWay.current = null;
    },
    [key],
  );
  useEffect(() => {
    const go = () => {
      const { read: now } = latest.current;
      if (!now) return;
      const mine = (underWay.current = { again: false });
      const done = (r: Settled<T>) => {
        if (underWay.current !== mine) return;
        underWay.current = null;
        latest.current.settle(r);
        if (mine.again) go();
      };
      now().then(
        (value) => done({ value }),
        (error: unknown) => done({ error }),
      );
    };
    if (!read) {
      underWay.current = null;
      settle(null);
    } else if (underWay.current) underWay.current.again = true;
    else go();
  }, [key, turn, read === null]);
}

/** A read's latest answer, which stays when a later read fails; `failed` is why the last one did. */
export interface Kept<T> {
  value: T | null;
  at: number | null;
  failed: unknown;
  /** Reads it again at once. What an earlier read answered is still said to be old until it answers. */
  retry: () => void;
}
const NOT_KEPT = { value: null, at: null, failed: null };
export function useKeptRead<T>(read: (() => Promise<T>) | null, key: string, turn: unknown): Kept<T> {
  const [kept, setKept] = useState<Omit<Kept<T>, "retry">>(NOT_KEPT);
  const [attempt, setAttempt] = useState(0);
  useRead(read, `${key} ${attempt}`, turn, (r) => {
    if (r === null) setKept(NOT_KEPT);
    else if ("value" in r) setKept({ value: r.value, at: Date.now(), failed: null });
    else if (!(r.error instanceof Unauthorized)) setKept((k) => ({ ...k, failed: r.error }));
  });
  const retry = () => {
    setKept((k) => (k.value === null ? { ...k, failed: null } : k));
    setAttempt((n) => n + 1);
  };
  return { ...kept, retry };
}

/** The latest answer of a read; null until it answers, and after it fails. */
function useQuietRead<T>(read: (() => Promise<T>) | null, key: string, turn: unknown): T | null {
  const [value, setValue] = useState<T | null>(null);
  useRead(read, key, turn, (r) => setValue(r && "value" in r ? r.value : null));
  return value;
}

export const useDrain = (workspaceId: string, on: boolean, tick: number): Drain | null =>
  useQuietRead(on ? () => apiGet<Drain>(`${ws(workspaceId)}/drain`) : null, workspaceId, tick);

export const useSubscriptions = (workspaceId: string, on: boolean, tick: number): Kept<Subscription[]> =>
  useKeptRead(
    on
      ? async () => {
          const { items } = await apiGet<{ items: Subscription[] }>(`${ws(workspaceId)}/subscriptions`);
          if (!Array.isArray(items)) throw new TypeError("no list of subscriptions");
          return items;
        }
      : null,
    workspaceId,
    tick,
  );
