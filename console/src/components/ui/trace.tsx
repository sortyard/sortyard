// shadcn Trace (changelog 2026-10-14), copied in (SY-DEC-023): a vertical list of lines, each a
// status marker and a header, optionally expandable. Expansion is a native <details>, so a
// collapsed body is still in the DOM and no state is kept.
import type { HTMLAttributes, ReactNode } from "react";
import { cn } from "../../lib";

export function Trace({ className, ...props }: HTMLAttributes<HTMLOListElement>) {
  return <ol className={cn("flex flex-col gap-2 border-l border-slate-200 pl-4", className)} {...props} />;
}

export function TraceItem({
  header,
  children,
  className,
}: {
  header: ReactNode;
  children?: ReactNode;
  className?: string;
}) {
  return (
    <li className={cn("text-sm", className)}>
      {children ? (
        <details>
          <summary className="cursor-pointer">{header}</summary>
          <div className="mt-2 flex flex-col gap-2">{children}</div>
        </details>
      ) : (
        <div>{header}</div>
      )}
    </li>
  );
}
