import { useEffect, useState } from "react";
import { Button } from "../components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";

export const RETRY_AFTER_MS = 10_000;

/** The Sortyard mark: its name, as every screen's frame shows it. */
export const Mark = () => <div className="text-lg font-semibold text-slate-900 dark:text-slate-100">Sortyard</div>;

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
          <Mark />
          <CardTitle>{loading ? "Checking your session" : "Sortyard is not answering."}</CardTitle>
        </CardHeader>
        <CardContent className="flex gap-3">
          {(!loading || slow) && (
            <Button className="h-11" onClick={onRetry}>
              Retry
            </Button>
          )}
          <Button variant="outline" className="h-11" onClick={onSignOut}>
            Sign out
          </Button>
        </CardContent>
      </Card>
    </div>
  );
}
