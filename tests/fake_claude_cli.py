"""A stand-in for `claude setup-token`, run under the sign-in Job's pseudo-terminal in tests.

It prints what the CLI printed up to 2.1.x, with its colour codes: a banner, the authorize
URL (all of the OAuth parameters; 2.1.331 prints one opaque token instead — the sign-in
reads both shapes) and a prompt; reads one line from the terminal; and
prints a long-lived token for the code `good-code`, or Claude's OAuth error for any other code
(quoting the code back, which the sign-in must never pass on). It refuses to run with a
credential in its environment the sign-in must have removed. With FAKE_CLAUDE_SPLIT=1 it writes
the URL and the token in pieces, a moment apart, as a terminal may deliver them.
"""

from __future__ import annotations

import os
import sys
import time

TOKEN = "sk-ant-oat01-" + "FakeToken_" * 4 + "end"
URL = (
    "https://claude.ai/oauth/authorize?code=true&client_id=9d1c250a&response_type=code"
    "&redirect_uri=https%3A%2F%2Fconsole.anthropic.com%2Foauth%2Fcode%2Fcallback"
    "&scope=user%3Ainference&code_challenge=Xyz123&code_challenge_method=S256&state=St456"
)


def say(text: str) -> None:
    """Print, in two pieces a moment apart when FAKE_CLAUDE_SPLIT is set."""
    if os.environ.get("FAKE_CLAUDE_SPLIT"):
        half = len(text) // 2
        print(text[:half], end="", flush=True)
        time.sleep(0.8)
        text = text[half:]
    print(text, end="", flush=True)


def main() -> int:
    if sys.argv[1:] != ["setup-token"]:
        print("usage: claude setup-token")
        return 2
    if any(name.startswith(("ANTHROPIC_", "CLAUDE_CODE_")) for name in os.environ):
        print("a credential is already in the environment")
        return 3
    print("\x1b[1mWelcome to Claude Code\x1b[0m\r")
    print("Browser didn't open? Use the url below to sign in:\r\n\r")
    say(f"\x1b[2m{URL}\x1b[0m\r\n\r\n")
    print("Paste code here if prompted > ", end="", flush=True)
    code = sys.stdin.readline().strip()
    if code == "good-code":
        say(f"\r\nYour OAuth token (valid for 1 year):\r\n\r\n{TOKEN}\r\n")
        return 0
    print(
        f"\r\nOAuth error: Invalid code {code!r}. Make sure the full code was copied\r", flush=True
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
