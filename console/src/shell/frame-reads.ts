// What the frame shows of the workspace around every screen: how many asks wait, whether the
// workspace is drained, and the subscriptions that stopped working. Each read stands alone: until it
// answers, and after it fails, its element is left out (never a zero that may be wrong), and it is
// read again quietly: when an event says something changed, and every minute.
import { useEffect, useRef, useState } from "react";
import type { Subscription } from "../settings/subscriptions-api";
import { ApiError, Unauthorized, apiGet, followEvents, type ItemProject } from "./session";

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

/** Counts up each time the frame should read again, only while the page is visible. */
export function useRefresh(workspaceId: string): number {
  const [tick, setTick] = useState(0);
  useEffect(() => {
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
  }, [workspaceId]);
  return tick;
}

/** The latest answer of a read made again whenever `deps` change; null until it answers, and after
 * it fails. An older read never replaces a newer one's answer. */
function useQuietRead<T>(read: (() => Promise<T>) | null, deps: unknown[]): T | null {
  const [value, setValue] = useState<T | null>(null);
  const turn = useRef(0);
  useEffect(() => {
    const mine = ++turn.current;
    const settle = (v: T | null) => {
      if (turn.current === mine) setValue(v);
    };
    if (read) read().then(settle, () => settle(null));
    else setValue(null);
    return () => {
      turn.current++;
    };
  }, deps);
  return value;
}

/** How many asks wait in the projects given (null: not known). Known only when every project answered. */
export const useAskCount = (workspaceId: string, projects: ItemProject[] | null): number | null =>
  useQuietRead(
    projects &&
      (async () => {
        const lists = await Promise.all(
          projects.map((p) => apiGet<{ asks: unknown[] }>(`${ws(workspaceId)}/projects/${encodeURIComponent(p.project_id)}/asks`)),
        );
        return lists.reduce((n, l) => n + l.asks.length, 0);
      }),
    [workspaceId, projects],
  );

export const useDrain = (workspaceId: string, tick: number): Drain | null =>
  useQuietRead(() => apiGet<Drain>(`${ws(workspaceId)}/drain`), [workspaceId, tick]);

export const useSubscriptions = (workspaceId: string, tick: number): Subscription[] | null =>
  useQuietRead(async () => {
    const { items } = await apiGet<{ items: Subscription[] }>(`${ws(workspaceId)}/subscriptions`);
    return Array.isArray(items) ? items : null;
  }, [workspaceId, tick]);
