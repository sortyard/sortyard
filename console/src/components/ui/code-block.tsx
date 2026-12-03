// shadcn Code Block (changelog 2026-10-14), small size (SY-DEC-023). Children are rendered as a
// React text node only: the catalog passes plain text here, never markup.
import type { HTMLAttributes } from "react";
import { cn } from "../../lib";

export function CodeBlock({ className, children, ...props }: HTMLAttributes<HTMLPreElement>) {
  return (
    <pre
      className={cn("max-h-80 overflow-auto rounded-md border border-slate-200 bg-slate-50 p-2 text-xs text-slate-800", className)}
      {...props}
    >
      <code className="whitespace-pre-wrap break-words font-mono">{children}</code>
    </pre>
  );
}
