"""A stand-in for `claude setup-token`, run under the sign-in Job's pseudo-terminal in tests.

It prints what the real CLI prints, with its colour codes: a banner, the authorize URL (all of
the parameters the sign-in checks for) and a prompt; reads one line from the terminal; and
prints a long-lived token for the code `good-code`, or Claude's OAuth error for any other code.
It refuses to run with a credential in its environment the sign-in must have removed.
"""

from __future__ import annotations

import os
import sys

TOKEN = "sk-ant-oat01-" + "FakeToken_" * 4 + "end"
URL = (
    "https://claude.ai/oauth/authorize?code=true&client_id=9d1c250a&response_type=code"
    "&redirect_uri=https%3A%2F%2Fconsole.anthropic.com%2Foauth%2Fcode%2Fcallback"
    "&scope=user%3Ainference&code_challenge=Xyz123&code_challenge_method=S256&state=St456"
)


def main() -> int:
    if sys.argv[1:] != ["setup-token"]:
        print("usage: claude setup-token")
        return 2
    if any(name.startswith(("ANTHROPIC_", "CLAUDE_CODE_")) for name in os.environ):
        print("a credential is already in the environment")
        return 3
    print("\x1b[1mWelcome to Claude Code\x1b[0m\r")
    print("Browser didn't open? Use the url below to sign in:\r\n\r")
    print(f"\x1b[2m{URL}\x1b[0m\r\n\r")
    print("Paste code here if prompted > ", end="", flush=True)
    code = sys.stdin.readline().strip()
    if code == "good-code":
        print(f"\r\nYour OAuth token (valid for 1 year):\r\n\r\n{TOKEN}\r\n", flush=True)
        return 0
    print("\r\nOAuth error: Invalid code. Please make sure the full code was copied\r", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
