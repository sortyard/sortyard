import { useMemo } from "react";
import { encodeQr, qrPath, type Ecc } from "./qr";
import { cn } from "../../lib";

/** A scannable QR code for a URL (dark on white in both themes, 4-module quiet zone). */
export function QrCode({ value, label, ecc = "M", className }: { value: string; label: string; ecc?: Ecc; className?: string }) {
  const g = useMemo(() => {
    try {
      const m = encodeQr(value, ecc);
      return { n: m.size + 8, d: qrPath(m) };
    } catch {
      return null;
    }
  }, [value, ecc]);
  if (!g) return null;
  return (
    <svg
      role="img"
      aria-label={label}
      viewBox={`0 0 ${g.n} ${g.n}`}
      shapeRendering="crispEdges"
      className={cn("shrink-0 rounded-md bg-white", className)}
    >
      <path d={g.d} fill="#000" />
    </svg>
  );
}
