// Renders A2UI v1.0 messages against Sortyard's own catalog only (SY-DEC-023).
import { A2uiSurface } from "@a2ui/react";
import { MessageProcessor } from "@a2ui/web_core";
import { useEffect, useMemo, useState } from "react";
import { catalog } from "./registry";

// The library's message processor accepts mixin props (`@accessibility`, whose label lands in an
// aria-label) that the catalog schema rejects, and they would bypass text.tsx. A component carrying
// any key outside the schema's own is refused before the processor sees it.
function refuseUndeclaredProps(messages: unknown[]) {
  type Msg = { updateComponents?: { components?: Record<string, unknown>[] }; createSurface?: { components?: Record<string, unknown>[] } };
  for (const m of messages as Msg[]) {
    for (const c of [...(m?.updateComponents?.components ?? []), ...(m?.createSurface?.components ?? [])]) {
      const impl = catalog.components.get(String(c?.component));
      if (!impl) continue;
      const allowed = new Set(["id", "component", ...Object.keys((impl.schema as unknown as { shape: object }).shape)]);
      for (const k of Object.keys(c)) {
        if (!allowed.has(k)) throw new Error(`${String(c.component)} ${String(c.id)}: property ${k} is not in the catalog schema`);
      }
    }
  }
}

export function Surfaces({ messages }: { messages: unknown[] }) {
  const processor = useMemo(() => {
    refuseUndeclaredProps(messages);
    const p = new MessageProcessor([catalog]);
    p.processMessages(messages as never);
    return p;
  }, [messages]);
  const [surfaces, setSurfaces] = useState(() => [...processor.model.surfacesMap.values()]);
  useEffect(() => {
    const sync = () => setSurfaces([...processor.model.surfacesMap.values()]);
    sync();
    const a = processor.onSurfaceCreated(sync);
    const b = processor.onSurfaceDeleted(sync);
    return () => {
      a.unsubscribe();
      b.unsubscribe();
    };
  }, [processor]);
  return (
    <div className="flex flex-col gap-4">
      {surfaces.map((s) => (
        <A2uiSurface key={s.id} surface={s as never} />
      ))}
    </div>
  );
}
