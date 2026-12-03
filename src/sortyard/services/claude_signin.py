"""`sortyard-worker sign-in claude`: the short Job that signs the workspace in to Claude Code.

Claude Code has no device code: `claude setup-token` prints an authorize URL, the person signs
in and pastes back a code, and the CLI prints a long-lived token (sk-ant-oat01-...). This runs
the CLI under a pseudo-terminal (it prompts only on a terminal), and talks to the API through
one Secret the chart makes, `sortyard-sign-in-claude`, in the worker namespace (one flow at a
time):

- the Job writes what the API shows as annotations: the flow it serves, its state
  (`awaiting_code`, `verifying`, `complete`, `failed`), the authorize URL and a reason. The API
  reads them as metadata only;
- the API writes the person's code into the Secret's data (`code`); the Job reads it, clears
  it, and types it into the CLI;
- the token the CLI prints goes straight to the credential store (`byos/claude/<name>`, a
  merge patch of `sortyard-credential-byos-claude`): never into an annotation, a log line, the
  termination message or anything the API reads.

The Job's service account may get and patch the channel Secret and patch the credential Secret
of its kind, nothing else. Legacy reference: k3s-harness control-plane/auth.py claude_start,
claude_submit (the pty handling and the URL and token patterns are taken from there).
"""

from __future__ import annotations

import base64
import contextlib
import os
import re
import select
import subprocess
import time
from collections.abc import Callable, Mapping
from typing import Any

from sortyard.lane.jobs import MERGE_PATCH, METADATA_ONLY, JobsError, KubeJobs
from sortyard.secrets import CredentialStoreError
from sortyard.secrets.kubernetes import KubernetesCredentialStore, namespace_of
from sortyard.secrets.slots import keys_of

CHANNEL = "sortyard-sign-in-claude"
PREFIX = "sign-in.sortyard.io/"
CODE_KEY = "code"
KIND = "byos/claude"

TOKEN = re.compile(r"sk-ant-oat01-[A-Za-z0-9_-]+")
URL = re.compile(r"https://[^\s\"']*oauth/authorize[^\s\"']*")
URL_PARAMS = ("code=", "client_id=", "redirect_uri=", "code_challenge=", "state=")
REFUSED = re.compile(r"OAuth error[^\n]*|Invalid code[^\n]*")
ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][0-9A-B]")

URL_SECONDS = 45
CODE_SECONDS = 15 * 60
VERIFY_SECONDS = 120


class SignInError(Exception):
    """The sign-in failed; the text is shown to the person and never holds a token."""


class Channel:
    """The chart-made Secret the API and this Job talk through."""

    def __init__(self, client: KubeJobs, flow: str) -> None:
        self._client, self.flow = client, flow
        self._path = f"{client._core}/secrets/{CHANNEL}"

    def report(self, state: str, **fields: str) -> None:
        notes = {PREFIX + "flow": self.flow, PREFIX + "state": state}
        notes |= {PREFIX + key.replace("_", "-"): value for key, value in fields.items()}
        self._client._call(
            "PATCH",
            self._path,
            {"metadata": {"annotations": notes}},
            accept=METADATA_ONLY,
            content=MERGE_PATCH,
        )

    def take_code(self) -> str | None:
        """The code the API wrote for this flow, cleared as it is taken; None when none yet."""
        found = self._client._call("GET", self._path) or {}
        notes = (found.get("metadata") or {}).get("annotations") or {}
        if notes.get(PREFIX + "flow") != self.flow:
            raise SignInError("the channel serves another sign-in now")
        value = (found.get("data") or {}).get(CODE_KEY)
        if not value:
            return None
        self._client._call(
            "PATCH",
            self._path,
            {"data": {CODE_KEY: None}},
            accept=METADATA_ONLY,
            content=MERGE_PATCH,
        )
        return base64.b64decode(value).decode().strip()


class ApiChannel:
    """The API's side of the channel (`sortyard.api.subscription_ports.ClaudeChannel`): it reads
    metadata only and writes the code without reading the Secret's data back."""

    def __init__(self, client: KubeJobs) -> None:
        self._client = client
        self._path = f"{client._core}/secrets/{CHANNEL}"

    def _patch(self, patch: dict[str, Any]) -> None:
        try:
            done = self._client._call(
                "PATCH", self._path, patch, absent=404, accept=METADATA_ONLY, content=MERGE_PATCH
            )
        except JobsError as error:
            raise CredentialStoreError(str(error)) from None
        if done is None:
            raise CredentialStoreError(f"the sign-in channel Secret {CHANNEL} does not exist")

    def request(self, flow: str, name: str) -> None:
        notes = {
            "flow": flow,
            "name": name,
            "state": "requested",
            "authorize-url": "",
            "reason": "",
        }
        self._patch(
            {
                "metadata": {"annotations": {PREFIX + k: v for k, v in notes.items()}},
                "data": {CODE_KEY: None},
            }
        )

    def notes(self) -> dict[str, str]:
        try:
            found = self._client._call("GET", self._path, absent=404, accept=METADATA_ONLY)
        except JobsError as error:
            raise CredentialStoreError(str(error)) from None
        notes = ((found or {}).get("metadata") or {}).get("annotations") or {}
        return {k.removeprefix(PREFIX): v for k, v in notes.items() if k.startswith(PREFIX)}

    def send_code(self, flow: str, code: str) -> None:
        encoded = base64.b64encode(code.encode()).decode()
        self._patch(
            {
                "metadata": {"annotations": {PREFIX + "state": "verifying"}},
                "data": {CODE_KEY: encoded},
            }
        )

    def cancel(self, flow: str) -> None:
        if self.notes().get("flow") == flow:
            self._patch(
                {
                    "metadata": {"annotations": {PREFIX + "state": "cancelled"}},
                    "data": {CODE_KEY: None},
                }
            )


def clean(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    return ANSI.sub("", text)


def authorize_url(text: str) -> str | None:
    """The authorize URL the CLI printed, rejoined when the terminal wrapped it."""
    found = URL.search(text)
    if not found:
        return None
    if all(p in found.group(0) for p in URL_PARAMS):
        return found.group(0)
    joined, i = [], found.start()
    while i < len(text) and text[i] not in " \t\"'":
        if text[i] == "\n":
            if text[i + 1 : i + 2] == "\n":
                break
        else:
            joined.append(text[i])
        i += 1
    url = "".join(joined)
    return url if all(p in url for p in URL_PARAMS) else None


class Terminal:
    """The CLI under a pseudo-terminal, wide enough that it does not wrap the URL."""

    def __init__(self, argv: list[str], env: Mapping[str, str]) -> None:
        import fcntl
        import pty
        import struct
        import termios

        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 48, 512, 0, 0))
        self.proc = subprocess.Popen(
            argv, stdin=slave, stdout=slave, stderr=slave, env=dict(env), close_fds=True
        )
        os.close(slave)
        self.seen = b""

    def read_until(self, done: Callable[[str], bool], seconds: float) -> str:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not done(clean(self.seen)):
            ready, _, _ = select.select([self.master], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(self.master, 65536)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                self.seen += chunk
            elif self.proc.poll() is not None:
                break
        return clean(self.seen)

    def type(self, text: str) -> None:
        os.write(self.master, text.encode())
        time.sleep(0.3)
        os.write(self.master, b"\r")

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        os.close(self.master)


def cli_env(environ: Mapping[str, str], home: str) -> dict[str, str]:
    """The CLI's environment: its own config directory, and no credential it could use
    instead of signing in."""
    env = {k: v for k, v in environ.items() if not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))}
    env |= {"CLAUDE_CONFIG_DIR": home, "HOME": home, "TERM": "xterm-256color"}
    return env


def sign_in(
    channel: Channel,
    store: Any,
    name: str,
    argv: list[str],
    env: Mapping[str, str],
    *,
    poll_seconds: float = 2.0,
    code_seconds: float = CODE_SECONDS,
) -> str:
    """Run one sign-in to its end; the reason it completed. Raises SignInError otherwise."""
    terminal = Terminal(argv, env)
    try:
        text = terminal.read_until(lambda t: authorize_url(t) is not None, URL_SECONDS)
        url = authorize_url(text)
        if url is None:
            raise SignInError("could not read the authorize URL from claude setup-token")
        channel.report("awaiting_code", authorize_url=url, reason="")
        end = time.monotonic() + code_seconds
        code = None
        while code is None:
            if time.monotonic() > end or terminal.proc.poll() is not None:
                raise SignInError("no code was entered in time; start the sign-in again")
            code = channel.take_code()
            if code is None:
                time.sleep(poll_seconds)
        if not 4 <= len(code) <= 512 or any(ord(c) < 33 or ord(c) == 127 for c in code):
            raise SignInError("that does not look like an authorize code")
        channel.report("verifying", reason="")
        terminal.type(code)
        out = terminal.read_until(
            lambda t: bool(TOKEN.search(t) or REFUSED.search(t)), VERIFY_SECONDS
        )
        token = TOKEN.search(out)
        if token is None:
            refused = REFUSED.search(out)
            raise SignInError(
                f"Claude refused the code ({refused.group(0)[:120]}): codes are single-use and"
                " expire fast; start again and use the fresh authorize link"
                if refused
                else "claude setup-token printed no token: the code may be wrong or expired"
            )
        (key,) = keys_of(KIND)
        try:
            # The write names the flow, so the status the API records is bound to it.
            store.put(f"{KIND}/{name}", {key: token.group(0).encode()}, revision=channel.flow)
        except (CredentialStoreError, ValueError) as error:
            raise SignInError(f"the credential store refused the token: {error}") from None
        return "signed in: the token is stored"
    finally:
        terminal.close()


def main(argv: list[str], environ: Mapping[str, str] = os.environ) -> int:
    """`sortyard-worker sign-in claude`: SORTYARD_SIGN_IN_FLOW, SORTYARD_SIGN_IN_NAME."""
    if argv != ["claude"]:
        print("usage: sortyard-worker sign-in claude", flush=True)
        return 2
    flow, name = environ["SORTYARD_SIGN_IN_FLOW"], environ["SORTYARD_SIGN_IN_NAME"]
    client = KubeJobs.in_cluster(namespace_of(environ), environ=environ)
    channel = Channel(client, flow)
    command = environ.get("SORTYARD_CLAUDE_COMMAND") or "claude"
    home = environ.get("SORTYARD_SIGN_IN_HOME") or "/tmp/claude-sign-in"
    os.makedirs(home, mode=0o700, exist_ok=True)
    try:
        reason = sign_in(
            channel,
            KubernetesCredentialStore(client, environ=environ),
            name,
            [command, "setup-token"],
            cli_env(environ, home),
        )
    except (SignInError, JobsError, OSError) as error:
        message = str(error) if isinstance(error, SignInError) else type(error).__name__
        with contextlib.suppress(JobsError):  # the Job's deadline then ends the flow
            channel.report("failed", reason=message[:300])
        print(f"sign-in failed: {message[:300]}", flush=True)
        return 1
    channel.report("complete", reason=reason)
    print(reason, flush=True)
    return 0
