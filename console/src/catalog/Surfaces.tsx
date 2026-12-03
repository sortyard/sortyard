// Renders A2UI messages against Sortyard's own catalog only (SY-DEC-023). Nothing is checked here
// on the wire shape: the catalog is enforced where each component renders (components.tsx), so
// every message shape the MessageProcessor accepts is held to the same rules.
import { A2uiSurface } from "@a2ui/react";
import { MessageProcessor } from "@a2ui/web_core";
import { useEffect, useMemo, useState } from "react";
import { catalog } from "./registry";

// The processor walks every property of every component for function calls and rejects the whole
// message set when one is unknown; the catalog has no functions, so a call inside a Link's params
// would discard the surface and its valid siblings. Link renders a malformed params as literal text,
// so the call key is renamed there (wherever a Link component sits in the messages), which makes
// it an ordinary malformed entry for Link to fall back on. Nothing else is rewritten.
const DEPTH = 64;
function defang(v: unknown, depth: number): unknown {
  if (depth > DEPTH || typeof v !== "object" || v === null) return v;
  if (Array.isArray(v)) return v.map((x) => defang(x, depth + 1));
  const o = v as Record<string, unknown>;
  const isLink = o.component === "Link";
  const out: Record<string, unknown> = {};
  for (const [k, x] of Object.entries(o)) {
    Object.defineProperty(out, k, {
      value: isLink && k === "params" ? neutralize(x, 0) : defang(x, depth + 1),
      enumerable: true, writable: true, configurable: true,
    });
  }
  return out;
}
function neutralize(v: unknown, depth: number): unknown {
  if (depth > DEPTH || typeof v !== "object" || v === null) return v;
  if (Array.isArray(v)) return v.map((x) => neutralize(x, depth + 1));
  const out: Record<string, unknown> = {};
  for (const [k, x] of Object.entries(v as Record<string, unknown>)) {
    Object.defineProperty(out, k === "@call" ? "x-call" : k, { value: neutralize(x, depth + 1), enumerable: true, writable: true, configurable: true });
  }
  return out;
}

function process(messages: unknown[]): MessageProcessor<never> | null {
  try {
    const p = new MessageProcessor([catalog] as never);
    p.processMessages(defang(messages, 0) as never);
    return p as never;
  } catch {
    // A malformed message set shows nothing rather than a half-built surface.
    return null;
  }
}

export function Surfaces({ messages }: { messages: unknown[] }) {
  const processor = useMemo(() => process(messages), [messages]);
  const [surfaces, setSurfaces] = useState(() => [...(processor?.model.surfacesMap.values() ?? [])]);
  useEffect(() => {
    if (!processor) return setSurfaces([]);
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
