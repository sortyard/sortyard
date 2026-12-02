import { useCallback, useEffect, useState } from "react";
import { Shell } from "./shell/Shell";
import { SignIn } from "./shell/SignIn";
import {
  Unauthorized,
  clearSession,
  fetchSession,
  getToken,
  setToken,
  type Session,
} from "./shell/session";

// The frame: sign-in (a fixed, hand-built screen), then the shell around an empty content area.
export function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [checking, setChecking] = useState(() => getToken() !== null);
  const [error, setError] = useState<string | null>(null);

  const signOut = useCallback(() => {
    clearSession();
    setSession(null);
  }, []);
  const unauthorized = useCallback(() => {
    clearSession();
    setSession(null);
    setError("Your session is no longer valid. Sign in again.");
  }, []);

  useEffect(() => {
    const token = getToken();
    if (!token) return;
    fetchSession(token).then(setSession, (e) => {
      // A 401 already cleared the session; a 503 or network failure keeps the token.
      setError(
        e instanceof Unauthorized
          ? "Your session is no longer valid. Sign in again."
          : "Could not reach the API. Reload to try again.",
      );
    }).finally(() => setChecking(false));
  }, []);

  async function signIn(token: string) {
    setError(null);
    try {
      const s = await fetchSession(token);
      setToken(token);
      setSession(s);
    } catch (e) {
      setError(e instanceof Unauthorized ? "That token was not accepted." : "Could not reach the API.");
    }
  }

  if (checking) return null;
  if (!session) return <SignIn onSubmit={signIn} error={error} />;
  return <Shell session={session} onSignOut={signOut} onUnauthorized={unauthorized} />;
}
