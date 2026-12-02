import { useCallback, useEffect, useState } from "react";
import { Shell } from "./shell/Shell";
import { SignIn } from "./shell/SignIn";
import {
  Unauthorized,
  clearSession,
  fetchSession,
  getToken,
  onSessionRejected,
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

  // A 401 on any call (any screen) returns to sign-in.
  useEffect(() => onSessionRejected(unauthorized), [unauthorized]);

  useEffect(() => {
    const token = getToken();
    if (!token) return;
    let live = true;
    // Ignore a response once this effect is replaced or the token is no longer current.
    const current = () => live && getToken() === token;
    fetchSession(token)
      .then(
        (s) => {
          if (current()) setSession(s);
        },
        (e) => {
          if (!current() && !(e instanceof Unauthorized)) return;
          // A 401 already cleared the session. Any other failure also drops the token, so the
          // sign-in screen never leaves a credential the user cannot sign out of.
          if (live) {
            clearSession();
            setError(
              e instanceof Unauthorized
                ? "Your session is no longer valid. Sign in again."
                : "Could not reach the API. Sign in again.",
            );
          }
        },
      )
      .finally(() => {
        if (live) setChecking(false);
      });
    return () => {
      live = false;
    };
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
