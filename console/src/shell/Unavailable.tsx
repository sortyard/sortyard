import { useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";

export const RETRY_AFTER_MS = 10_000;

// Loading and unavailable both offer Sign out at once; loading offers Retry after 10 s.
export function Unavailable({
  loading = false,
  onRetry,
  onSignOut,
}: {
  loading?: boolean;
  onRetry: () => void;
  onSignOut: () => void;
}) {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    if (!loading) return;
    const t = setTimeout(() => setSlow(true), RETRY_AFTER_MS);
    return () => clearTimeout(t);
  }, [loading]);
  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-50 p-6 dark:bg-slate-900">
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle>{loading ? "Checking your session…" : "Sortyard is unavailable"}</CardTitle>
        </CardHeader>
        <CardContent className="flex gap-3">
          {(!loading || slow) && (
            <button onClick={onRetry} className="rounded bg-slate-900 px-3 py-1.5 text-white">
              Retry
            </button>
          )}
          <button onClick={onSignOut} className="rounded border px-3 py-1.5">
            Sign out
          </button>
        </CardContent>
      </Card>
    </div>
  );
}
