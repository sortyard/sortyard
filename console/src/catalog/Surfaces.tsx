// Renders A2UI messages against Sortyard's own catalog only (SY-DEC-023). Nothing is checked here
// on the wire shape: the catalog is enforced where each component renders (components.tsx), so
// every message shape the MessageProcessor accepts is held to the same rules.
import { A2uiSurface } from "@a2ui/react";
import { MessageProcessor } from "@a2ui/web_core";
import { useEffect, useMemo, useState } from "react";
import { catalog } from "./registry";

function process(messages: unknown[]): MessageProcessor<never> | null {
  try {
    const p = new MessageProcessor([catalog] as never);
    p.processMessages(messages as never);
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
