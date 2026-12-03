import { useCallback, useEffect, useState } from "react";
import { Shell } from "./shell/Shell";
import { SignIn } from "./shell/SignIn";
import { Unavailable } from "./shell/Unavailable";
import {
  Unauthorized,
  clearSession,
  fetchSession,
  getToken,
  onSessionRejected,
  setToken,
  type Session,
} from "./shell/session";

type Phase = "checking" | "unavailable" | "in" | "out";

const EXPIRED = "Your session is no longer valid. Sign in again.";

// The frame: sign-in (a fixed, hand-built screen), then the shell around an empty content area.
// Session rules: the token is cleared only by a 401 to a request made with that same token
// (session.ts apiGet) or by sign-out; a network error, timeout or 5xx keeps it and offers
// Retry and Sign out; loading shows Sign out at once and Retry after 10 s.
export function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [phase, setPhase] = useState<Phase>(() => (getToken() !== null ? "checking" : "out"));
  const [attempt, setAttempt] = useState(0);
  // A token typed into the sign-in form, held here (not stored) until GET /v1/session accepts it.
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const signOut = useCallback(() => {
    clearSession();
    setPending(null);
    setSession(null);
    setError(null);
    setPhase("out");
  }, []);
  // Called only when apiGet cleared the current token after a 401 for it.
  const rejected = useCallback(() => {
    setSession(null);
    setError(EXPIRED);
    setPhase("out");
  }, []);

  useEffect(() => onSessionRejected(rejected), [rejected]);

  // The startup check; a retry runs it again. A response counts only while this attempt is
  // live and the token it was sent with is still the stored one.
  useEffect(() => {
    if (phase !== "checking") return;
    const token = pending ?? getToken();
    if (!token) {
      setPhase("out");
      return;
    }
    let live = true;
    const current = () => live && (pending !== null || getToken() === token);
    fetchSession(token).then(
      (s) => {
        if (!current()) return;
        if (pending !== null) {
          setToken(pending);
          setPending(null);
        }
        setSession(s);
        setPhase("in");
      },
      (e) => {
        // A 401 for the current token already cleared it and signed out (rejected); a stale
        // 401 changes nothing.
        if (!current()) return;
        if (pending !== null && e instanceof Unauthorized) {
          setPending(null);
          setError("That token was not accepted.");
          setPhase("out");
          return;
        }
        if (e instanceof Unauthorized) return;
        setPhase("unavailable");
      },
    );
    return () => {
      live = false;
    };
  }, [phase, attempt]);

  const retry = () => {
    setAttempt((n) => n + 1);
    setPhase("checking");
  };

  async function signIn(token: string) {
    setError(null);
    setPending(token);
    setAttempt((n) => n + 1);
    setPhase("checking");
  }

  if (phase === "checking") return <Unavailable loading onRetry={retry} onSignOut={signOut} />;
  if (phase === "unavailable") return <Unavailable onRetry={retry} onSignOut={signOut} />;
  if (phase === "out" || !session) return <SignIn onSubmit={signIn} error={error} />;
  return <Shell session={session} onSignOut={signOut} />;
}
