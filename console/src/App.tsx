import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { resetCredentials } from "./settings/credential-store";
import { resetProviders } from "./settings/provider-store";
import { Overview } from "./shell/Overview";
import { Shell, initialTheme } from "./shell/Shell";
import { SignIn } from "./shell/SignIn";
import { Unavailable } from "./shell/Unavailable";
import {
  EXTEND_EVERY_MS,
  Unauthorized,
  clearSession,
  clearSignInError,
  endCookieSession,
  extendCookieSession,
  fetchSession,
  getEpoch,
  getToken,
  onSessionRejected,
  readSignInError,
  setSessionPrincipal,
  setToken,
  type Session,
} from "./shell/session";

type Phase = "checking" | "unavailable" | "in" | "out";

const EXPIRED = "Your session is no longer valid. Sign in again.";

// The frame: sign-in (a fixed, hand-built screen), then the shell around the Overview, an A2UI surface.
// A person signs in through the identity provider: the API holds the session as an HttpOnly
// cookie, and the startup check finds it (a 401 there is simply "not signed in"). A break-glass
// API token, when one is entered, is used instead.
// Session rules: the token is cleared only by a 401 to a request made with that same token
// (session.ts apiGet) or by sign-out; a network error, timeout or 5xx keeps it and offers
// Retry and Sign out; loading shows Sign out at once and Retry after 10 s.
export function App() {
  const [session, setSession] = useState<Session | null>(null);
  const [phase, setPhase] = useState<Phase>("checking");
  const [attempt, setAttempt] = useState(0);
  // True while the stored token is a fresh sign-in that GET /v1/session has not yet accepted.
  const fresh = useRef(false);
  // What the identity provider's sign-in reported, when it came back refused.
  const [error, setError] = useState<string | null>(readSignInError);
  useEffect(() => clearSignInError(), []);

  // The stored theme is applied here, at the frame: the sign-in screen renders
  // before the shell exists, so a theme only the shell applies never reaches it.
  // The shell's own effect keeps it current from the toggle.
  useLayoutEffect(() => {
    document.documentElement.classList.toggle("dark", initialTheme() === "dark");
  }, []);

  const signOut = useCallback(() => {
    const done = () => {
      clearSession();
      resetProviders();
      resetCredentials();
      fresh.current = false;
      setSession(null);
      setError(null);
      setPhase("out");
    };
    if (getToken() !== null) {
      done();
      return;
    }
    // An identity-provider session ends only when the API confirms it: until then the cookie
    // may still be live, so the console does not claim to be signed out (Retry, Sign out).
    void endCookieSession().then((ended) => (ended ? done() : setPhase("unavailable")));
  }, []);
  // Called only when apiGet cleared the current token after a 401 for it.
  const rejected = useCallback(() => {
    resetProviders();
    resetCredentials();
    setSession(null);
    setError(fresh.current ? "That token was not accepted." : EXPIRED);
    fresh.current = false;
    setPhase("out");
  }, []);

  useEffect(() => onSessionRejected(rejected), [rejected]);

  // The startup check; a retry runs it again. A response counts only while this attempt is
  // live and the token it was sent with is still the stored one.
  useEffect(() => {
    if (phase !== "checking") return;
    const token = getToken();
    // No token: look for the identity provider's session cookie.
    const probe = token === null;
    let live = true;
    const epoch = getEpoch();
    const current = () => live && getEpoch() === epoch && getToken() === token;
    fetchSession(token, probe).then(
      (s) => {
        if (!current()) return;
        if (probe) setSessionPrincipal(s.actor?.id ?? null);
        fresh.current = false;
        setSession(s);
        setPhase("in");
      },
      (e) => {
        // A 401 for the current token already cleared it and signed out (rejected); a stale
        // 401 changes nothing. With no token, a 401 means no session yet: the sign-in screen.
        if (!current()) return;
        if (e instanceof Unauthorized) {
          if (probe) setPhase("out");
          return;
        }
        setPhase("unavailable");
      },
    );
    return () => {
      live = false;
    };
  }, [phase, attempt]);

  // While the console is open, hidden or not, the person stays signed in: their cookie session is
  // extended once the startup check has found it and every 30 minutes after. A break-glass token
  // is never extended.
  useEffect(() => {
    if (phase !== "in" || getToken() !== null) return;
    void extendCookieSession();
    const timer = setInterval(() => void extendCookieSession(), EXTEND_EVERY_MS);
    return () => clearInterval(timer);
  }, [phase]);

  const retry = () => {
    setAttempt((n) => n + 1);
    setPhase("checking");
  };

  async function signIn(token: string) {
    setError(null);
    fresh.current = true;
    setToken(token); // kept in sessionStorage at once, so a reload during an outage keeps it
    setAttempt((n) => n + 1);
    setPhase("checking");
  }

  if (phase === "checking") return <Unavailable key={attempt} loading onRetry={retry} onSignOut={signOut} />;
  if (phase === "unavailable") return <Unavailable key={attempt} onRetry={retry} onSignOut={signOut} />;
  if (phase === "out" || !session) return <SignIn onSubmit={signIn} error={error} />;
  return (
    <Shell session={session} onSignOut={signOut}>
      <Overview session={session} />
    </Shell>
  );
}
