// A saved view at its console route (owner intent I96): getView, the client-side check against the
// catalog, the surface, then each binding read with the session token and the route parameters and
// written at its data-model path (updateDataModel), read again every refresh_seconds (minimum 5)
// while the page is visible. A binding that fails shows its error in place of its data; the others
// still render. Only GET reads a binding names are made, through apiGet: nothing is ever written.
import { useEffect, useMemo, useState } from "react";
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
  return <ViewSurface key={load.view.id} view={load.view} workspaceId={workspaceId} params={params} />;
}

type Answer = { ok: true; value: unknown } | { ok: false; error: string };

function ViewSurface({ view, workspaceId, params }: { view: ConsoleView; workspaceId: string; params: Record<string, string> }) {
  const bindings = useMemo(() => view.spec.bindings ?? [], [view]);
  const [answers, setAnswers] = useState<Record<number, Answer>>({});
  const paramsKey = JSON.stringify(params);

  useEffect(() => {
    let live = true;
    setAnswers({});
    const read = (b: Binding, i: number) => {
      let url: string;
      try {
        url = bindingUrl(b, workspaceId, params);
      } catch (e) {
        return setAnswers((a) => ({ ...a, [i]: { ok: false, error: describe(e) } }));
      }
      apiGet<unknown>(url).then(
        (value) => live && setAnswers((a) => ({ ...a, [i]: { ok: true, value } })),
        (e) => live && !(e instanceof Unauthorized) && setAnswers((a) => ({ ...a, [i]: { ok: false, error: describe(e) } })),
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
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bindings, workspaceId, paramsKey]);

  const surfaceId = useMemo(() => {
    const create = view.spec.a2ui.find((m) => (m as { createSurface?: unknown }).createSurface) as { createSurface: { surfaceId: string } } | undefined;
    return create?.createSurface.surfaceId ?? "";
  }, [view]);
  const updates = useMemo(
    () =>
      bindings.flatMap((b, i) => {
        const a = answers[i];
        return a?.ok ? [{ version: "1.0", updateDataModel: { surfaceId, path: b.path, value: a.value } }] : [];
      }),
    [answers, bindings, surfaceId],
  );
  const failed = bindings.flatMap((b, i) => {
    const a = answers[i];
    return a && !a.ok ? [{ b, error: a.error }] : [];
  });

  return (
    <div className="flex flex-col gap-3">
      {failed.map(({ b, error }) => (
        <p key={b.path} role="alert" data-binding={b.path} className="rounded border border-red-300 px-2 py-1 text-sm text-red-700 dark:text-red-300">
          {b.path} ({b.operation}): {error}
        </p>
      ))}
      <Surfaces messages={view.spec.a2ui} updates={updates} />
    </div>
  );
}
