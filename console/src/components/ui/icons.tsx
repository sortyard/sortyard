// The lucide icon the copied-in Trace uses, inline (lucide-react is not a dependency: it would cost
// bundle bytes the cap does not have). Lucide is ISC, its icons derived in part from Feather (MIT);
// both notices ship in THIRD-PARTY-NOTICES.txt (console/scripts/manifest.mjs).
import type { ComponentProps } from "react";

const icon = (d: string) =>
  function Icon(props: ComponentProps<"svg">) {
    return (
      <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" {...props}>
        <path d={d} />
      </svg>
    );
  };
export const ChevronRightIcon = icon("m9 18 6-6-6-6");
