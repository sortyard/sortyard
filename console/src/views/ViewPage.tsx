// A saved view at its console route (owner intent I96): getView, the client-side check against the
// catalog, the surface, then each binding read with the session token and the route parameters and
// written at its data-model path (updateDataModel), read again every refresh_seconds (minimum 5)
// while the page is visible. A binding that fails shows its error in place of its data; the others
// still render. A list answer is read through all its pages (next_cursor): the first read shows its
// rows page by page, a refresh replaces the shown rows only once its whole answer is in. Until a
// binding's first answer its list components show Loading, never their empty text. Only GET reads a binding names are made, through apiGet: nothing is ever written.
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { boundPaths, failedAt, type BindingState, type FailedBinding } from "../catalog/components";
import { Surfaces } from "../catalog/Surfaces";
import { ApiError, Unauthorized, apiGet } from "../shell/session";
import { getView, type Binding, type ConsoleView } from "./api";
import { BindingError, MAX_PAGES, bindingUrl, paramsFromPositional, readAllPages, readMorePages, refreshMs, routeParamNames, truncated, viewErrors, withoutWords, type ViewTarget } from "./runtime";

type Load = { state: "loading" } | { state: "failed"; message: string } | { state: "refused"; errors: string[] } | { state: "ready"; view: ConsoleView };

const describe = (e: unknown): string =>
  e instanceof BindingError
    ? e.message
    : e instanceof ApiError
      ? `HTTP ${e.status}${e.detail ? `: ${e.detail}` : ""}`
      : "Sortyard is unavailable.";

export function ViewPage({ workspaceId, target, askParams }: {
  workspaceId: string;
  target: ViewTarget;
  /** Shown in place of a view some of whose route parameters are `missing`; `params` are those its address gave. */
  askParams?: (view: ConsoleView, params: Record<string, string>, missing: string[]) => ReactNode;
}) {
  const { viewId } = target;
  const [load, setLoad] = useState<Load>({ state: "loading" });
  useEffect(() => {
    let live = true;
    setLoad({ state: "loading" });
    getView(workspaceId, viewId).then(
      (view) => {
        if (!live) return;
        const errors = viewErrors(view?.spec);
        setLoad(errors.length ? { state: "refused", errors } : { state: "ready", view });
      },
      (e) => {
        if (!live || e instanceof Unauthorized) return;
        setLoad({ state: "failed", message: e instanceof ApiError && e.status === 404 ? `No view ${viewId}.` : describe(e) });
      },
    );
    return () => {
      live = false;
    };
  }, [workspaceId, viewId]);

  if (load.state === "loading") return <p role="status">Loading view…</p>;
  if (load.state === "failed") return <p role="alert">{load.message}</p>;
  if (load.state === "refused")
    return (
      <div role="alert" className="flex flex-col gap-1">
        <p>This view cannot be shown: it breaks the console's catalog.</p>
        <ul className="list-disc pl-5 text-sm">
          {load.errors.map((e) => (
            <li key={e}>{e}</li>
          ))}
        </ul>
      </div>
    );
  const params = target.params ?? paramsFromPositional(load.view.spec.route, target.positional ?? []);
  const missing = routeParamNames(load.view.spec.route).filter((n) => !Object.hasOwn(params, n));
  if (askParams && missing.length > 0) return askParams(load.view, params, missing);
  // A new set of route parameters starts a new surface: nothing read for the old ones stays on screen.
  return <ViewSurface key={`${load.view.id} ${JSON.stringify(params)}`} view={load.view} workspaceId={workspaceId} params={params} />;
}

// A list's answer carries how many of its pages were read, so the page count shown and the count a
// refresh reads again are always those of the answer on screen. A `partial` one holds the first
// pages of a list whose first read is still under way.
type Answer = { ok: true; value: unknown; pages: number; partial?: boolean } | { ok: false; error: string };
// The component every surface renders from (A2UI v1.0).
const ROOT = "root";
type Msg = Record<string, { surfaceId?: unknown; components?: unknown } | undefined>;

function ViewSurface({ view, workspaceId, params }: { view: ConsoleView; workspaceId: string; params: Record<string, string> }) {
  const bindings = useMemo(() => view.spec.bindings ?? [], [view]);
  const [answers, setAnswers] = useState<Record<number, Answer>>({});
  // How many pages each binding's applied list answer read; set only where an answer is applied
  // (settle), so a read that loses to a newer answer never changes it.
  const pages = useRef<Record<number, number>>({});
  // The page limit of a 'load more' still under way, by binding (one at a time: its control is
  // disabled while it reads), so a refresh starting meanwhile reads the pages it may reach.
  const pending = useRef<Record<number, { asked: number } | undefined>>({});
  // How many pages a read of a binding's list takes: MAX_PAGES, or the pages the viewer has reached.
  const limit = (i: number) => Math.max(MAX_PAGES, pages.current[i] ?? 0, pending.current[i]?.asked ?? 0);
  // Reads the next MAX_PAGES pages of a binding's list from the cursor its answer kept.
  const more = useRef<(i: number) => void>(() => {});
  const [reading, setReading] = useState<Record<number, boolean>>({});
  // The answer last applied to each binding (settle), for reading on from the cursor it kept.
  const kept = useRef<Record<number, Answer | undefined>>({});

  useEffect(() => {
    let live = true;
    // Each binding's reads are numbered; an answer is applied unless a later read's answer already
    // was, so a slow earlier read (or its timeout) never replaces a newer answer, and reads slower
    // than the refresh period still land as they settle.
    const latest = bindings.map(() => 0);
    const applied = bindings.map(() => 0);
    // The read whose pages are shown as they arrive, by binding: the first to bring one. Reads
    // older than it are stale from then on, as they are once a later answer was applied.
    const growing = bindings.map(() => 0);
    // Every answer, from every path (a read, a refresh, a 'load more', their failures), is applied
    // here and only here: a stale one changes nothing, neither the screen nor the page count. A
    // failure keeps the page count the viewer reached.
    const settle = (i: number, n: number, a: Answer) => {
      if (!live || n <= applied[i] || n < growing[i]) return;
      applied[i] = n;
      kept.current[i] = a;
      if (a.ok) pages.current[i] = a.pages;
      setAnswers((all) => ({ ...all, [i]: a }));
    };
    // The first pages of a list, shown while the rest is read, only until any read of the binding
    // has settled: from then on the rows (or the error) on screen stay until a whole answer. Pages
    // of one read only, so an overlapping refresh never takes back rows the first read showed.
    const grow = (i: number, n: number, value: unknown, read: number) => {
      if (!live || applied[i] !== 0 || (growing[i] !== 0 && growing[i] !== n)) return;
      growing[i] = n;
      setAnswers((all) => ({ ...all, [i]: { ok: true, value, pages: read, partial: true } }));
    };
    const read = (b: Binding, i: number) => {
      const n = ++latest[i];
      let url: string;
      try {
        url = bindingUrl(b, workspaceId, params);
      } catch (e) {
        return settle(i, n, { ok: false, error: describe(e) });
      }
      // A list's every page is read (next_cursor), so no row is left out unseen.
      const count = { pages: 0 };
      readAllPages(url, (u) => apiGet<unknown>(u).then((v) => withoutWords(b.operation, v)), limit(i), count, (soFar) => grow(i, n, soFar, count.pages)).then(
        (value) => settle(i, n, { ok: true, value, pages: count.pages }),
        (e) => !(e instanceof Unauthorized) && settle(i, n, { ok: false, error: describe(e) }),
      );
    };
    // Reading on: the same GET read from the answer's retained next_cursor, its rows added to the
    // answer's; it is numbered like any read, so a refresh that lands later still wins, and the
    // refreshes after it read as many pages as the viewer has reached. When a refresh already under
    // way replaced the answer it reads on from, its rows are older than those on screen: it reads
    // on again from the answer that did, so no row that answer brought is taken back.
    more.current = (i: number) => {
      const b = bindings[i];
      const a = kept.current[i];
      if (!b || !a?.ok) return;
      const n = ++latest[i];
      let url: string;
      try {
        url = bindingUrl(b, workspaceId, params);
      } catch (e) {
        return settle(i, n, { ok: false, error: describe(e) });
      }
      // The shown answer read `a.pages` pages. A refresh that starts while this read is under way
      // reads the pages it may reach; once it ends, refreshes read the pages of whichever answer
      // was applied (settle): this one's when it wins, never a count from one that lost.
      const asked = { asked: a.pages + MAX_PAGES };
      pending.current[i] = asked;
      const count = { pages: 0 };
      setReading((r) => ({ ...r, [i]: true }));
      const done = () => {
        if (pending.current[i] === asked) pending.current[i] = undefined;
        if (live) setReading((r) => ({ ...r, [i]: false }));
      };
      readMorePages(url, (u) => apiGet<unknown>(u), a.value, MAX_PAGES, count).then(
        (value) => {
          done();
          const now = kept.current[i];
          if (live && n > applied[i] && now !== a && now?.ok) {
            // One that already holds the pages asked for, or the whole list, needs nothing more.
            if (now.pages < asked.asked && truncated(now.value)) more.current(i);
            return;
          }
          settle(i, n, { ok: true, value, pages: a.pages + count.pages });
        },
        (e) => {
          done();
          if (!(e instanceof Unauthorized)) settle(i, n, { ok: false, error: describe(e) });
        },
      );
    };
    const visible = () => document.visibilityState !== "hidden";
    bindings.forEach(read);
    // Each refreshing binding's period starts at its last read. A period that ends while the page
    // is hidden reads nothing and leaves the binding due: coming back reads it at once and starts a
    // new period from that read. Coming back before a period ended reads nothing, so two reads of a
    // binding are never closer than its period (minimum 5 s).
    const due = bindings.map(() => false);
    const timers: (ReturnType<typeof setInterval> | undefined)[] = bindings.map(() => undefined);
    const start = (b: Binding, i: number) => {
      const ms = refreshMs(b);
      if (ms === null) return;
      if (timers[i] !== undefined) clearInterval(timers[i]);
      timers[i] = setInterval(() => {
        if (visible()) read(b, i);
        else due[i] = true;
      }, ms);
    };
    bindings.forEach(start);
    const onVisible = () => {
      if (!visible()) return;
      bindings.forEach((b, i) => {
        if (!due[i]) return;
        due[i] = false;
        read(b, i);
        start(b, i);
      });
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      live = false;
      timers.forEach((t) => t !== undefined && clearInterval(t));
      document.removeEventListener("visibilitychange", onVisible);
    };
    // The key of this component holds the view and the route parameters.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bindings, workspaceId]);

  // Each surface has its own data model; the paths its rendered components bind to say which
  // bindings it shows. Only components reachable from the surface's root render, so only theirs count.
  const surfaces = useMemo(() => {
    const declared = new Map<string, Map<string, Record<string, unknown>>>();
    for (const m of view.spec.a2ui as Msg[]) {
      const body = m.createSurface ?? m.updateComponents;
      if (typeof body?.surfaceId !== "string") continue;
      const byId = declared.get(body.surfaceId) ?? new Map<string, Record<string, unknown>>();
      if (Array.isArray(body.components))
        for (const c of body.components)
          if (typeof c === "object" && c !== null && typeof (c as { id?: unknown }).id === "string")
            byId.set((c as { id: string }).id, c as Record<string, unknown>);
      declared.set(body.surfaceId, byId);
    }
    const paths = new Map<string, Set<string>>();
    for (const [surfaceId, byId] of declared) {
      const set = new Set<string>();
      const seen = new Set<string>();
      const visit = (id: unknown) => {
        if (typeof id !== "string" || seen.has(id)) return;
        seen.add(id);
        const c = byId.get(id);
        if (!c) return;
        boundPaths(c, set);
        if (Array.isArray(c.children)) c.children.forEach(visit);
        visit(c.child);
      };
      visit(ROOT);
      paths.set(surfaceId, set);
    }
    return paths;
  }, [view]);
  // A binding's answer goes to every surface; a failed one deletes what it wrote before (A2UI:
  // an explicit null value), so a stale value never stays on screen beside its error. The deletions
  // go first and the answers after them, outermost path first, so a failed binding whose path
  // overlaps an answered one never erases that answer.
  const updates = useMemo(() => {
    const depth = (p: string) => p.split("/").filter(Boolean).length;
    const failedFirst = bindings
      .map((b, i) => ({ b, a: answers[i] }))
      .filter((x): x is { b: Binding; a: Answer } => x.a !== undefined)
      .sort((x, y) => (x.a.ok === y.a.ok ? depth(x.b.path) - depth(y.b.path) : x.a.ok ? 1 : -1));
    return [...surfaces.keys()].flatMap((surfaceId) =>
      failedFirst.map(({ b, a }) => ({ version: "1.0", updateDataModel: { surfaceId, path: b.path, value: a.ok ? a.value : null } })),
    );
  }, [answers, bindings, surfaces]);
  // A failed binding's error is shown by each component bound to its path, in place of that
  // component's data; one no component binds shows it at the top of the first surface.
  const failed = useMemo<FailedBinding[]>(
    () =>
      bindings.flatMap((b, i) => {
        const a = answers[i];
        if (!a || a.ok) return [];
        const answeredBelow = bindings.filter((o, j) => answers[j]?.ok && o.path.startsWith(b.path + "/")).map((o) => o.path);
        return [{ path: b.path, answeredBelow, error: <BindingAlert key={b.path} binding={b} error={a.error} /> }];
      }),
    [answers, bindings],
  );
  // Which bindings have their whole answer: only a list of one of these can be said to be empty.
  const states = useMemo<BindingState[]>(
    () =>
      bindings.map((b, i) => {
        const a = answers[i];
        return { path: b.path, answered: !!a?.ok && !a.partial };
      }),
    [answers, bindings],
  );
  const notices = useMemo(() => {
    const out: Record<string, ReactNode> = {};
    const first = [...surfaces.keys()][0];
    if (first === undefined) return out;
    const unbound = failed.filter((f) => ![...surfaces.values()].some((paths) => [...paths].some((p) => failedAt(f, p))));
    // A list longer than the pages the console reads says so: its rows are never cut silently.
    const partial = bindings.flatMap((b, i) => {
      const a = answers[i];
      return a?.ok && !a.partial && truncated(a.value)
        ? [<BindingPartial key={`partial ${b.path}`} binding={b} pages={a.pages} reading={!!reading[i]} onMore={() => more.current(i)} />]
        : [];
    });
    if (unbound.length || partial.length)
      out[first] = (
        <>
          {unbound.map((f) => f.error)}
          {partial}
        </>
      );
    return out;
  }, [answers, bindings, failed, reading, surfaces]);

  return <Surfaces messages={view.spec.a2ui} updates={updates} notices={notices} failed={failed} bindings={states} />;
}

function BindingAlert({ binding, error }: { binding: Binding; error: string }) {
  return (
    <p role="alert" data-binding={binding.path} className="rounded border border-red-300 px-2 py-1 text-sm text-red-700 dark:text-red-300">
      {binding.path} ({binding.operation}): {error}
    </p>
  );
}

// A list cut at its page limit says so and lets the viewer read on from the cursor it kept.
function BindingPartial({ binding, pages, reading, onMore }: { binding: Binding; pages: number; reading: boolean; onMore: () => void }) {
  return (
    <div className="flex items-center gap-2 rounded border border-amber-300 px-2 py-1 text-sm text-amber-800 dark:text-amber-300">
      <p role="status" data-binding={binding.path}>
        {binding.path} ({binding.operation}): more rows than the first {pages} pages; only those are shown
      </p>
      <button type="button" className="rounded border border-amber-400 px-2" disabled={reading} onClick={onMore}>
        {reading ? "Loading more rows…" : `Load more (the next ${MAX_PAGES} pages)`}
      </button>
    </div>
  );
}
