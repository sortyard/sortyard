// A saved view at its console route (owner intent I96): getView, the client-side check against the
// catalog, the surface, then each binding read with the session token and the route parameters and
// written at its data-model path (updateDataModel), read again every refresh_seconds (minimum 5)
// while the page is visible. A binding that fails shows its error in place of its data; the others
// still render. A list answer is read through all its pages (next_cursor). Only GET reads a binding names are made, through apiGet: nothing is ever written.
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { boundPaths, failedAt, type FailedBinding } from "../catalog/components";
import { Surfaces } from "../catalog/Surfaces";
import { ApiError, Unauthorized, apiGet } from "../shell/session";
import { getView, type Binding, type ConsoleView } from "./api";
import { BindingError, MAX_PAGES, bindingUrl, paramsFromPositional, readAllPages, readMorePages, refreshMs, truncated, viewErrors, type ViewTarget } from "./runtime";

type Load = { state: "loading" } | { state: "failed"; message: string } | { state: "refused"; errors: string[] } | { state: "ready"; view: ConsoleView };

const describe = (e: unknown): string =>
  e instanceof BindingError
    ? e.message
    : e instanceof ApiError
      ? `HTTP ${e.status}${e.detail ? `: ${e.detail}` : ""}`
      : "Sortyard is unavailable.";

export function ViewPage({ workspaceId, target }: { workspaceId: string; target: ViewTarget }) {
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
  // A new set of route parameters starts a new surface: nothing read for the old ones stays on screen.
  return <ViewSurface key={`${load.view.id} ${JSON.stringify(params)}`} view={load.view} workspaceId={workspaceId} params={params} />;
}

type Answer = { ok: true; value: unknown } | { ok: false; error: string };
// The component every surface renders from (A2UI v1.0).
const ROOT = "root";
type Msg = Record<string, { surfaceId?: unknown; components?: unknown } | undefined>;

function ViewSurface({ view, workspaceId, params }: { view: ConsoleView; workspaceId: string; params: Record<string, string> }) {
  const bindings = useMemo(() => view.spec.bindings ?? [], [view]);
  const [answers, setAnswers] = useState<Record<number, Answer>>({});
  // How many pages of each binding's list a read takes: MAX_PAGES, and MAX_PAGES more each time the
  // viewer reads on past the limit, so a refresh keeps the rows they already reached.
  const pages = useRef<Record<number, number>>({});
  // Reads the next MAX_PAGES pages of a binding's list from the cursor its answer kept.
  const more = useRef<(i: number) => void>(() => {});
  const [reading, setReading] = useState<Record<number, boolean>>({});
  // The answers on screen, for reading on from the cursor the shown answer kept.
  const shownRef = useRef(answers);
  shownRef.current = answers;

  useEffect(() => {
    let live = true;
    // Each binding's reads are numbered; an answer is applied unless a later read's answer already
    // was, so a slow earlier read (or its timeout) never replaces a newer answer, and reads slower
    // than the refresh period still land as they settle.
    const latest = bindings.map(() => 0);
    const applied = bindings.map(() => 0);
    const settle = (i: number, n: number) => {
      if (!live || n <= applied[i]) return false;
      applied[i] = n;
      return true;
    };
    const answer = (i: number, a: Answer) => setAnswers((all) => ({ ...all, [i]: a }));
    const read = (b: Binding, i: number) => {
      const n = ++latest[i];
      let url: string;
      try {
        url = bindingUrl(b, workspaceId, params);
      } catch (e) {
        return answer(i, { ok: false, error: describe(e) });
      }
      // A list's every page is read (next_cursor), so no row is left out unseen.
      readAllPages(url, (u) => apiGet<unknown>(u), pages.current[i] ?? MAX_PAGES).then(
        (value) => settle(i, n) && answer(i, { ok: true, value }),
        (e) => !(e instanceof Unauthorized) && settle(i, n) && answer(i, { ok: false, error: describe(e) }),
      );
    };
    // Reading on: the same GET read from the answer's retained next_cursor, its rows added to the
    // answer's; it is numbered like any read, so a refresh that lands later still wins, and the
    // refreshes after it read as many pages as the viewer has reached.
    more.current = (i: number) => {
      const b = bindings[i];
      const a = shownRef.current[i];
      if (!b || !a?.ok) return;
      let url: string;
      try {
        url = bindingUrl(b, workspaceId, params);
      } catch (e) {
        return answer(i, { ok: false, error: describe(e) });
      }
      const n = ++latest[i];
      // The shown answer stopped at its page limit, so it read exactly `had` pages. A refresh that
      // starts while this read is under way already reads the pages it may reach; once it lands,
      // refreshes read exactly the pages it reached (no more when the list ended sooner, and none
      // added when it failed).
      const had = pages.current[i] ?? MAX_PAGES;
      const asked = had + MAX_PAGES;
      pages.current[i] = asked;
      const count = { pages: 0 };
      const reached = (p: number) => {
        if (pages.current[i] === asked) pages.current[i] = p;
      };
      setReading((r) => ({ ...r, [i]: true }));
      const done = () => live && setReading((r) => ({ ...r, [i]: false }));
      readMorePages(url, (u) => apiGet<unknown>(u), a.value, MAX_PAGES, count).then(
        (value) => {
          reached(had + count.pages);
          done();
          if (settle(i, n)) answer(i, { ok: true, value });
        },
        (e) => {
          reached(had);
          done();
          if (!(e instanceof Unauthorized) && settle(i, n)) answer(i, { ok: false, error: describe(e) });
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
  const notices = useMemo(() => {
    const out: Record<string, ReactNode> = {};
    const first = [...surfaces.keys()][0];
    if (first === undefined) return out;
    const unbound = failed.filter((f) => ![...surfaces.values()].some((paths) => [...paths].some((p) => failedAt(f, p))));
    // A list longer than the pages the console reads says so: its rows are never cut silently.
    const partial = bindings.flatMap((b, i) => {
      const a = answers[i];
      return a?.ok && truncated(a.value)
        ? [<BindingPartial key={`partial ${b.path}`} binding={b} pages={pages.current[i] ?? MAX_PAGES} reading={!!reading[i]} onMore={() => more.current(i)} />]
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

  return <Surfaces messages={view.spec.a2ui} updates={updates} notices={notices} failed={failed} />;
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
