// A saved view at its console route (owner intent I96): getView, the client-side check against the
// catalog, the surface, then each binding read with the session token and the route parameters and
// written at its data-model path (updateDataModel), read again every refresh_seconds (minimum 5)
// while the page is visible. A binding that fails shows its error in place of its data; the others
// still render. Only GET reads a binding names are made, through apiGet: nothing is ever written.
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { Surfaces } from "../catalog/Surfaces";
import { ApiError, Unauthorized, apiGet } from "../shell/session";
import { getView, type Binding, type ConsoleView } from "./api";
import { BindingError, bindingUrl, paramsFromPositional, refreshMs, viewErrors, type ViewTarget } from "./runtime";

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
type Msg = Record<string, { surfaceId?: unknown; components?: unknown } | undefined>;

/** Every data-model path a surface's components bind to (`{"@path": ...}`), at any depth. */
function boundPaths(v: unknown, out = new Set<string>()): Set<string> {
  if (Array.isArray(v)) v.forEach((x) => boundPaths(x, out));
  else if (typeof v === "object" && v !== null)
    for (const [k, x] of Object.entries(v)) {
      if (k === "@path" && typeof x === "string") out.add(x);
      else boundPaths(x, out);
    }
  return out;
}
const under = (path: string, binding: string) => path === binding || path.startsWith(binding + "/");

function ViewSurface({ view, workspaceId, params }: { view: ConsoleView; workspaceId: string; params: Record<string, string> }) {
  const bindings = useMemo(() => view.spec.bindings ?? [], [view]);
  const [answers, setAnswers] = useState<Record<number, Answer>>({});

  useEffect(() => {
    let live = true;
    // Each binding's reads are numbered; only the newest one's answer is applied, so a slow earlier
    // read (or its timeout) never replaces a newer answer.
    const latest = bindings.map(() => 0);
    const answer = (i: number, a: Answer) => setAnswers((all) => ({ ...all, [i]: a }));
    const read = (b: Binding, i: number) => {
      const n = ++latest[i];
      let url: string;
      try {
        url = bindingUrl(b, workspaceId, params);
      } catch (e) {
        return answer(i, { ok: false, error: describe(e) });
      }
      apiGet<unknown>(url).then(
        (value) => live && n === latest[i] && answer(i, { ok: true, value }),
        (e) => live && n === latest[i] && !(e instanceof Unauthorized) && answer(i, { ok: false, error: describe(e) }),
      );
    };
    const visible = () => document.visibilityState !== "hidden";
    bindings.forEach(read);
    const timers = bindings.map((b, i) => {
      const ms = refreshMs(b);
      return ms === null ? undefined : setInterval(() => visible() && read(b, i), ms);
    });
    // Coming back to the page reads every refreshing binding at once rather than waiting a period.
    const onVisible = () => visible() && bindings.forEach((b, i) => refreshMs(b) !== null && read(b, i));
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      live = false;
      timers.forEach((t) => t !== undefined && clearInterval(t));
      document.removeEventListener("visibilitychange", onVisible);
    };
    // The key of this component holds the view and the route parameters.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bindings, workspaceId]);

  // Each surface has its own data model; the paths its components bind to say which bindings it shows.
  const surfaces = useMemo(() => {
    const paths = new Map<string, Set<string>>();
    for (const m of view.spec.a2ui as Msg[]) {
      const body = m.createSurface ?? m.updateComponents;
      if (typeof body?.surfaceId !== "string") continue;
      const set = paths.get(body.surfaceId) ?? new Set<string>();
      boundPaths(body.components, set);
      paths.set(body.surfaceId, set);
    }
    return paths;
  }, [view]);
  // A binding's answer goes to every surface; a failed one removes what it wrote before, so a stale
  // value never stays on screen beside its error.
  const updates = useMemo(
    () =>
      [...surfaces.keys()].flatMap((surfaceId) =>
        bindings.flatMap((b, i) => {
          const a = answers[i];
          if (!a) return [];
          return [{ version: "1.0", updateDataModel: a.ok ? { surfaceId, path: b.path, value: a.value } : { surfaceId, path: b.path } }];
        }),
      ),
    [answers, bindings, surfaces],
  );
  // A failed binding's error is shown inside each surface that renders it (or the first surface,
  // when none binds its path), where its data would have been.
  const notices = useMemo(() => {
    const out: Record<string, ReactNode> = {};
    const first = [...surfaces.keys()][0];
    bindings.forEach((b, i) => {
      const a = answers[i];
      if (!a || a.ok) return;
      const shown = [...surfaces].filter(([, paths]) => [...paths].some((p) => under(p, b.path))).map(([id]) => id);
      for (const id of shown.length ? shown : first !== undefined ? [first] : []) {
        out[id] = (
          <>
            {out[id]}
            <p key={b.path} role="alert" data-binding={b.path} className="rounded border border-red-300 px-2 py-1 text-sm text-red-700 dark:text-red-300">
              {b.path} ({b.operation}): {a.error}
            </p>
          </>
        );
      }
    });
    return out;
  }, [answers, bindings, surfaces]);

  return <Surfaces messages={view.spec.a2ui} updates={updates} notices={notices} />;
}
