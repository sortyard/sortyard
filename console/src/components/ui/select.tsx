// shadcn/ui Native Select (SY-DEC-023): the browser's own <select>, styled to the legacy
// console's look. The Radix Select is not copied in: a native control needs no dependency and
// is keyboard- and screen-reader-complete as it is.
import type { ComponentProps } from "react";
import { cn } from "../../lib";

export function Select({ className, ...props }: ComponentProps<"select">) {
  return (
    <select
      data-slot="select"
      className={cn(
        "h-9 w-full min-w-0 rounded-md border border-slate-300 bg-white px-2 py-1 text-sm text-slate-900 outline-none focus-visible:ring-2 focus-visible:ring-slate-400 disabled:cursor-not-allowed disabled:opacity-60 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100",
        className,
      )}
      {...props}
    />
  );
}
