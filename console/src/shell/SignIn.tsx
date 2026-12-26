import { useEffect, useState, type FormEvent } from "react";
import { Card, CardContent, CardHeader, CardTitle } from "../components/ui/card";
import { fetchSignInInfo, type SignInInfo } from "./session";

const FIELD =
  "rounded border border-slate-300 px-2 py-1 text-slate-900 dark:border-slate-600 dark:bg-slate-800 dark:text-slate-100";
const PRIMARY =
  "rounded bg-slate-900 px-3 py-1.5 text-white disabled:opacity-50 dark:bg-slate-100 dark:text-slate-900";
const LINK = "self-start text-sm text-slate-600 underline dark:text-slate-400";

// People sign in through the identity provider: a form post to the API, which sends the browser
// there and back (sortyard.api.signin) and keeps the session as a cookie. A declared first owner
// just signs in: the matching sign-in claims the workspace. A claim code, if they were given one,
// is optional, behind a link. Pasting an API token is for break-glass only, behind a link; it is
// the only way in when no identity provider is configured, and stays reachable while the
// console is still asking whether one is.
export function SignIn({
  onSubmit,
  onProvider,
  error,
}: {
  onSubmit: (token: string) => Promise<void>;
  /** The identity provider's form is being sent: the browser is about to leave the console. */
  onProvider: () => void;
  error: string | null;
}) {
  const [info, setInfo] = useState<SignInInfo | null>(null);
  const [claiming, setClaiming] = useState(false);
  const [breakGlass, setBreakGlass] = useState(false);

  useEffect(() => {
    let live = true;
    fetchSignInInfo().then((i) => {
      if (live) setInfo(i);
    });
    return () => {
      live = false;
    };
  }, []);

  const provider = info?.enabled === true;
  return (
    <div className="flex min-h-screen items-center justify-center bg-slate-50 p-6 dark:bg-slate-900">
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle>Sign in to Sortyard</CardTitle>
        </CardHeader>
        <CardContent className="flex flex-col gap-4">
          {error && (
            <p role="alert" className="text-red-600 dark:text-red-400">
              {error}
            </p>
          )}
          {info === null && <p className="text-sm text-slate-500">Loading…</p>}
          {provider && (
            <form method="post" action="/v1/auth/start" onSubmit={onProvider} className="flex flex-col gap-3">
              {claiming && (
                <>
                  <label htmlFor="owner-claim">Owner claim code</label>
                  <input id="owner-claim" name="claim" type="password" autoComplete="off" className={FIELD} />
                </>
              )}
              <button type="submit" className={PRIMARY}>
                Sign in with {info.label ?? "your identity provider"}
              </button>
              {!claiming && (
                <button type="button" className={LINK} onClick={() => setClaiming(true)}>
                  I have an owner claim code
                </button>
              )}
            </form>
          )}
          {info !== null && !provider && (
            <p className="text-sm text-slate-600 dark:text-slate-400">
              No identity provider is configured on this installation: sign in with an API token.
            </p>
          )}
          {(info === null || provider) && !breakGlass ? (
            <button type="button" className={LINK} onClick={() => setBreakGlass(true)}>
              Break-glass: sign in with an API token
            </button>
          ) : (
            <TokenForm onSubmit={onSubmit} />
          )}
        </CardContent>
      </Card>
    </div>
  );
}

function TokenForm({ onSubmit }: { onSubmit: (token: string) => Promise<void> }) {
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!token.trim()) return;
    setBusy(true);
    try {
      await onSubmit(token.trim());
    } finally {
      setBusy(false);
    }
  }
  return (
    <form onSubmit={submit} className="flex flex-col gap-3">
      <label htmlFor="api-token">API token</label>
      <input
        id="api-token"
        type="password"
        autoComplete="off"
        value={token}
        onChange={(e) => setToken(e.target.value)}
        className={FIELD}
      />
      <button type="submit" disabled={busy} className={PRIMARY}>
        Sign in
      </button>
    </form>
  );
}
