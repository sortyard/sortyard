/** What stands where rows are still being read: their shape, and the word for a screen reader. */
export function Loading({ rows = 3 }: { rows?: number }) {
  return (
    <div role="status" className="flex flex-col gap-2">
      <span className="sr-only">Loading…</span>
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} aria-hidden className="h-16 rounded-lg bg-slate-200 motion-safe:animate-pulse dark:bg-slate-800" />
      ))}
    </div>
  );
}
