// shadcn/ui Input (SY-DEC-023), Tailwind styling adapted to the legacy console's look.
import type { ComponentProps } from "react";
import { cn } from "../../lib";

export function Input({ className, type = "text", ...props }: ComponentProps<"input">) {
  return (
    <input
      data-slot="input"
      type={type}
      className={cn(
        "h-9 w-full min-w-0 rounded-md border border-slate-300 bg-white px-3 py-1 text-sm text-slate-900 outline-none focus-visible:ring-2 focus-visible:ring-slate-400 disabled:cursor-not-allowed disabled:opacity-60 aria-invalid:border-red-500 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100",
        className,
      )}
      {...props}
    />
  );
}
