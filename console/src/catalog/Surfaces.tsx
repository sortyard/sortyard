// Renders A2UI v1.0 messages against Sortyard's own catalog only (SY-DEC-023).
import { A2uiSurface } from "@a2ui/react";
import { MessageProcessor } from "@a2ui/web_core";
import { useEffect, useMemo, useState } from "react";
import { catalog } from "./registry";

export function Surfaces({ messages }: { messages: unknown[] }) {
  const processor = useMemo(() => {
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
