import { useState } from "react";
import { exactTime, relativeTime } from "../../words";

/** A moment, as the console writes time ("12 min ago"); a tap or a hover shows the exact form. */
export function Time({ at }: { at: string }) {
  const [exact, setExact] = useState(false);
  const date = new Date(at);
  if (Number.isNaN(date.getTime())) return null;
  return (
    <button type="button" title={exactTime(date)} onClick={() => setExact(!exact)} className="-my-2 inline-flex min-h-11 min-w-11 items-center justify-center">
      <time dateTime={at}>{exact ? exactTime(date) : relativeTime(date)}</time>
    </button>
  );
}
