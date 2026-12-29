import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { beginDrafts, suspendDrafts } from "./inbox/drafts";
import { resetCredentials } from "./settings/credential-store";
import { resetProviders } from "./settings/provider-store";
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
  leavePlace,
  onSessionRejected,
  readSignInError,
  rememberPlace,
  returnToPlace,
  setSessionPrincipal,
  setToken,
  type Session,
} from "./shell/session";

type Phase = "checking" | "unavailable" | "in" | "out";

const EXPIRED = "You were signed out. Sign in and you will be back where you were.";

// The frame: sign-in (a fixed, hand-built screen), then the shell.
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
  // Set by a sign-out on purpose (a new object each time) until a startup check begun after it finds
  // a session. While it is set a refused read is no ended session, and no address is a place to
  // come back to, whatever the shell or the browser's Back wrote there since.
  const leaving = useRef<object | null>(null);
  // What the identity provider's sign-in reported, when it came back refused.
  const [error, setError] = useState<string | null>(readSignInError);
  useEffect(() => clearSignInError(), []);

  // The stored theme is applied here, at the frame: the sign-in screen renders
  // before the shell exists, so a theme only the shell applies never reaches it.
  // The shell's own effect keeps it current from the toggle.
  useLayoutEffect(() => {
    document.documentElement.classList.toggle("dark", initialTheme() === "dark");
  }, []);

  // The shell stays usable until the sign-out is answered and may write an address meanwhile, so
  // the place is left again once the shell is gone, however it went (confirmed, refused, failed).
  useLayoutEffect(() => {
    if (phase !== "in" && leaving.current) leavePlace();
  }, [phase]);

  // The session is over by a sign-out.
  const done = useCallback(() => {
    leaving.current ??= {};
    clearSession();
    resetProviders();
    resetCredentials();
    fresh.current = false;
    setSession(null);
    setError(null);
    setPhase("out");
  }, []);
  const signOut = useCallback(() => {
    // No page shows or writes what is typed from here on. It is dropped once the session is over
    // (done): if the API does not confirm that, the person may still be signed in, and finds it again.
    suspendDrafts();
    leavePlace();
    leaving.current = {};
    if (getToken() !== null) {
      done();
      return;
    }
    // An identity-provider session ends only when the API confirms it: until then the cookie
    // may still be live, so the console does not claim to be signed out (Retry, Sign out).
    void endCookieSession().then((ended) => {
      // A token entered since (a refused read already showed the sign-in screen) is another session.
      if (getToken() !== null) return;
      if (ended) return done();
      setPhase("unavailable");
    });
  }, []);
  // Called only when apiGet cleared the current token after a 401 for it.
  const rejected = useCallback(() => {
    resetProviders();
    resetCredentials();
    setSession(null);
    setError(fresh.current ? "That token was not accepted." : leaving.current ? null : EXPIRED);
    fresh.current = false;
    setPhase("out");
  }, []);

  useEffect(() => onSessionRejected(rejected), [rejected]);

  // The startup check; a retry runs it again. A response counts only while this attempt is
  // live and the token it was sent with is still the stored one.
  useEffect(() => {
    if (phase !== "checking") return;
    const token = getToken();
    const left = leaving.current;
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
        if (leaving.current === left) leaving.current = null; // not a sign-out sent during this check
        returnToPlace(); // before the shell mounts and reads the address
        beginDrafts(s); // before a page reads them
        setSession(s);
        setPhase("in");
      },
      (e) => {
        // A 401 for the current token already cleared it and signed out (rejected); a stale
        // 401 changes nothing. With no token, a 401 means no session yet: the sign-in screen.
        if (!current()) return;
        if (e instanceof Unauthorized) {
          // No session after a sign-out that was not confirmed: it is over after all.
          if (probe && leaving.current) done();
          else if (probe) setPhase("out");
          return;
        }
        setPhase("unavailable");
      },
    );
    return () => {
      live = false;
    };
  }, [phase, attempt]);

  // The browser's Back can show this page again as it was left, after another page of this tab began
  // a session or signed out: whose session it is now is asked again before anything typed shows.
  useEffect(() => {
    if (phase !== "in") return;
    const shownAgain = (e: PageTransitionEvent) => {
      if (e.persisted) setPhase("checking");
    };
    window.addEventListener("pageshow", shownAgain);
    return () => window.removeEventListener("pageshow", shownAgain);
  }, [phase]);

  // While the console is open, hidden or not, the person stays signed in: their cookie session is
  // extended once the startup check has found it and every 30 minutes after. A break-glass token
  // is never extended.
  useEffect(() => {
    if (phase !== "in" || getToken() !== null) return;
    let live = true;
    const extend = async () => {
      const ends = await extendCookieSession();
      // The shell warns before the session's end, so it is told of the new one.
      if (live && ends !== null) setSession((s) => s && { ...s, expires_at: ends });
    };
    void extend();
    const timer = setInterval(() => void extend(), EXTEND_EVERY_MS);
    return () => {
      live = false;
      clearInterval(timer);
    };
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
  if (phase === "out" || !session) return <SignIn onSubmit={signIn} onProvider={() => (leaving.current ? leavePlace() : rememberPlace())} error={error} />;
  return <Shell session={session} onSignOut={signOut} />;
}
