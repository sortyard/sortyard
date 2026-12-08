"""`sortyard-worker sign-in claude`: the short Job that signs the workspace in to Claude Code.

Claude Code has no device code: `claude setup-token` prints an authorize URL, the person signs
in and pastes back a code, and the CLI prints a long-lived token (sk-ant-oat01-...). This runs
the CLI under a pseudo-terminal (it prompts only on a terminal), and talks to the API through
one Secret the chart makes, `sortyard-sign-in-claude`, in the worker namespace (one flow at a
time):

- the Job writes what the API shows as annotations: the flow it serves, its state
  (`awaiting_code`, `storing`, `complete`, `failed`), the authorize URL and a reason, always one
  of this module's fixed messages (the CLI's own output can quote the code). The API reads them
  as metadata only;
- the API writes the person's code into the Secret's data (`code`, state `verifying`); the Job
  reads it, clears it, and types it into the CLI;
- the token the CLI prints, read only as a whole line, goes straight to the credential store
  (`byos/claude/<name>`, a merge patch of `sortyard-credential-byos-claude`, its revision the
  flow): never into an annotation, a log line, the termination message or anything the API
  reads.

Every write to the channel, by the API, the kernel service or the Job, is conditional (`swap`):
on what the channel says (its flow and state) and on the version read, so writes never cross.
A Job whose flow was cancelled, or that outlived it, writes nothing more; it claims `storing`
before it writes the token, and after that the API no longer cancels. A new flow takes the
channel only once the last one's Job can no longer write the store (`may_write`).

The write fence (R3): the kernel service admits a flow to write its slot (the credential's
fence label, `KubernetesCredentialStore.admit`) before it starts the flow's Job, and the Job's
write is one JSON patch whose first operation tests that the label still names its flow: the
API server checks it as it applies the patch, whenever the request lands. Every other write of
the slot (a removal, a rotation, a pasted value) clears the label, and the next flow's admission
replaces it, so a write of an older Job, or of a flow admitted for another workspace, is refused
by the store itself, however late it lands. The Job says it writes so (`fenced`, its flow, with
its first report).

A Job of an earlier image writes by a patch with no precondition, which the store cannot
refuse, and its client's timeout does not say the patch will not land. So `may_write` holds
for such a Job's flow until its write is settled: it completed (its write was answered), was
cancelled before it could claim the write, failed before it claimed it (`from`, as the kernel
service records it, or the Job's own reason), or its write is seen in the store (`landed`: the
slot's revision names the flow, its one write). No time stands for settled. Removing a
credential (`check_no_sign_in`) and starting the next sign-in (`ApiChannel.request`) both wait
on `may_write`.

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
from urllib.parse import parse_qsl, urlsplit

from sortyard.lane.jobs import MERGE_PATCH, METADATA_ONLY, JobsError, KubeJobs
from sortyard.secrets import CredentialStoreError
from sortyard.secrets.kubernetes import KubernetesCredentialStore, namespace_of
from sortyard.secrets.slots import keys_of

CHANNEL = "sortyard-sign-in-claude"
PREFIX = "sign-in.sortyard.io/"
CODE_KEY = "code"
KIND = "byos/claude"

# A token counts only as a whole line the CLI finished printing (the newline after it).
TOKEN = re.compile(r"(sk-ant-oat01-[A-Za-z0-9_-]+)[ \t]*\n")
URL = re.compile(r"https://[^\s\"']*oauth/authorize[^\s\"']*")
# The parameters the authorize URL carried up to Claude Code 2.1.x.
URL_PARAMS = ("code=", "client_id=", "redirect_uri=", "code_challenge=", "state=")
REFUSED = re.compile(r"OAuth error|Invalid code")
ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][0-9A-B]")

URL_SECONDS = 45
CODE_SECONDS = 15 * 60
VERIFY_SECONDS = 120


class SignInError(Exception):
    """The sign-in failed. The text is one of this module's fixed messages, shown to the
    person: never the CLI's output, which could echo the code."""


#: A Job serves the flow in these states; `cancelled` waits for the kernel service to stop it.
ACTIVE = (
    "requested",
    "admitting",
    "starting",
    "awaiting_code",
    "verifying",
    "storing",
    "cancelled",
)
#: The kernel service claimed the flow to admit it and start its Job (sign_in_launcher): once.
ADMITTING = "admitting"
#: The kernel service's reason for a flow it claimed and saw no Job of.
NOT_STARTED = "the sign-in Job could not be started; start the sign-in again"
#: The channel is free for a new flow in these (or with no flow at all).
IDLE = ("complete", "failed", "stopped")
_TRIES = 5
#: The Job's one reason for a failure after it claimed `storing` (its write was sent and its
#: outcome is not known to it): every earlier image reports it so too.
STORE_REFUSED = "the credential store refused the token"
#: The kernel service's reason for a Job that ended without reporting how.
JOB_ENDED = "the sign-in Job ended without finishing"


def may_write(notes: Mapping[str, str]) -> bool:
    """Whether the Job of the flow the channel serves (``notes``, as `notes_of`) may still
    write the credential store unrefused: the one answer `check_no_sign_in` and
    `ApiChannel.request` wait on. Not once it has completed (its write was answered), nor once
    it was cancelled before it claimed the write (a cancel is conditional on the flow not
    `storing`). A `failed` Job that writes fenced (`fenced` names the flow) may not: its write
    is refused by the store once anything else is written there or another flow is admitted.
    A `failed` Job of an earlier image (no `fenced`) may, until its write is settled: unless it
    failed before it claimed the write, or its write is seen in the store (`landed`)."""
    flow = notes.get("flow")
    if not flow:
        return False
    state = notes.get("state")
    if state in ("complete", "cancelled", "stopped"):
        return False
    if state != "failed":
        return True
    if notes.get("fenced") == flow or notes.get("landed") == flow:
        return False
    return unsettled(notes)


def unsettled(notes: Mapping[str, str]) -> bool:
    """Whether a `failed` flow's Job may have sent a write it did not see answered: it failed
    while it held `storing` (its own reason says so, or the kernel service recorded the state
    it failed from), or the kernel service marked it without recording that state (an earlier
    version did), so it may have."""
    reason, was = notes.get("reason"), notes.get("from")
    if reason == STORE_REFUSED:
        return True
    if reason == JOB_ENDED:
        return was is None or was == "storing"
    return False


def notes_of(found: dict[str, Any] | None) -> dict[str, str]:
    """The channel's annotations without their prefix."""
    notes = ((found or {}).get("metadata") or {}).get("annotations") or {}
    return {k.removeprefix(PREFIX): v for k, v in notes.items() if k.startswith(PREFIX)}


def swap(
    client: KubeJobs,
    when: Callable[[dict[str, str]], bool],
    notes: dict[str, str | None],
    data: dict[str, str | None] | None = None,
    *,
    with_data: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Patch the channel only if `when` holds of what it says now and nobody wrote it since
    (the read's resourceVersion is the patch's precondition; on a conflict it reads again).
    The answer: whether it was patched, and the channel as read (with its data only when
    `with_data`, which the API never asks for)."""
    path = f"{client._core}/secrets/{CHANNEL}"
    for _ in range(_TRIES):
        found = client._call(
            "GET", path, absent=404, accept="application/json" if with_data else METADATA_ONLY
        )
        if found is None:
            raise JobsError(f"the sign-in channel Secret {CHANNEL} does not exist")
        if not when(notes_of(found)):
            return False, found
        patch: dict[str, Any] = {
            "metadata": {
                "resourceVersion": found["metadata"].get("resourceVersion"),
                "annotations": {PREFIX + k: v for k, v in notes.items()},
            }
        }
        if data is not None:
            patch["data"] = data
        done = client._call(
            "PATCH", path, patch, absent=409, accept=METADATA_ONLY, content=MERGE_PATCH
        )
        if done is not None:
            return True, found
    raise JobsError("the sign-in channel kept changing under this write")


class Channel:
    """The Job's side of the chart-made Secret the API and the Job talk through. Every write is
    conditional: on the channel still serving this flow, not cancelled, and unchanged since it
    was read, so a Job that was cancelled, or outlived its flow, writes nothing."""

    def __init__(self, client: KubeJobs, flow: str) -> None:
        self._client, self.flow = client, flow

    def _mine(self, states: tuple[str, ...]) -> Callable[[dict[str, str]], bool]:
        return lambda n: n.get("flow") == self.flow and n.get("state") in states

    def report(self, state: str, *, after: tuple[str, ...], **fields: str) -> None:
        """Move the flow to `state` from one of `after`; SignInError when it was cancelled."""
        notes: dict[str, str | None] = {"state": state}
        notes |= {key.replace("_", "-"): value for key, value in fields.items()}
        done, _ = swap(self._client, self._mine(after), notes)
        if not done:
            raise SignInError("the sign-in was cancelled")

    def take_code(self) -> str | None:
        """The code the API wrote for this flow, cleared as it is taken; None when none yet."""
        done, found = swap(
            self._client,
            self._mine(("verifying",)),
            {},
            {CODE_KEY: None},
            with_data=True,
        )
        notes = notes_of(found)
        if notes.get("flow") != self.flow or notes.get("state") not in (
            "awaiting_code",
            "verifying",
        ):
            raise SignInError("the sign-in was cancelled")
        value = (found.get("data") or {}).get(CODE_KEY) if done else None
        return base64.b64decode(value).decode().strip() if value else None


class ApiChannel:
    """The API's side of the channel (`sortyard.api.subscription_ports.ClaudeChannel`): it reads
    metadata only and writes the code without reading the Secret's data back. Its writes are
    conditional like the Job's."""

    def __init__(self, client: KubeJobs) -> None:
        self._client = client

    def _swap(
        self,
        when: Callable[[dict[str, str]], bool],
        notes: dict[str, str | None],
        data: dict[str, str | None] | None = None,
    ) -> bool:
        try:
            done, _ = swap(self._client, when, notes, data)
        except JobsError as error:
            raise CredentialStoreError(str(error)) from None
        return done

    def request(self, flow: str, name: str) -> bool:
        notes: dict[str, str | None] = {
            "flow": flow,
            "name": name,
            "state": "requested",
            "authorize-url": None,
            "reason": None,
            "fenced": None,
            "from": None,
            "landed": None,
            "job-ended": None,
            "ended": None,
        }
        # Free once the last flow is over and its Job can no longer write (`may_write`).
        free = lambda n: not n.get("flow") or (n.get("state") in IDLE and not may_write(n))  # noqa: E731
        return self._swap(free, notes, {CODE_KEY: None})

    def notes(self) -> dict[str, str]:
        try:
            found = self._client._call(
                "GET", f"{self._client._core}/secrets/{CHANNEL}", absent=404, accept=METADATA_ONLY
            )
        except JobsError as error:
            raise CredentialStoreError(str(error)) from None
        return notes_of(found)

    def send_code(self, flow: str, code: str) -> bool:
        encoded = base64.b64encode(code.encode()).decode()
        waiting = lambda n: n.get("flow") == flow and n.get("state") == "awaiting_code"  # noqa: E731
        return self._swap(waiting, {"state": "verifying"}, {CODE_KEY: encoded})

    def cancel(self, flow: str) -> bool:
        """Ask the kernel service to stop the Job of `flow`; False once the Job is storing the
        credential (too late to cancel), and False for a flow the channel does not serve (it
        is missing, or was recreated without it): nothing then says that flow's Job will not
        write, so it is not taken for stopped."""
        live = ("requested", ADMITTING, "starting", "awaiting_code", "verifying")
        if self._swap(
            lambda n: n.get("flow") == flow and n.get("state") in live,
            {"state": "cancelled"},
            {CODE_KEY: None},
        ):
            return True
        notes = self.notes()
        return notes.get("flow") == flow and notes.get("state") not in ("storing", "complete")


def clean(raw: bytes) -> str:
    # The CLI's frame ends its lines \r\r\n: one line break, not a blank line.
    text = raw.decode("utf-8", "replace").replace("\r\r\n", "\n")
    return ANSI.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def _legacy(url: str) -> bool:
    """The pre-2.1.331 shape, whole: every named parameter present with a
    value (`state=` alone, or `not_state=`, does not count)."""
    try:
        pairs = dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))
    except ValueError:
        return False
    return all(pairs.get(param.removesuffix("=")) for param in URL_PARAMS)


def _complete(url: str) -> bool:
    """The whole authorize URL, not a prefix of it. The CLI printed the OAuth
    parameters (URL_PARAMS) up to 2.1.x; 2.1.331 prints one opaque query token
    instead — no parameters, no `&`, no `=` — so either shape counts, whole,
    and a prefix of either does not."""
    if _legacy(url):
        return True
    query = url.partition("?")[2]
    return bool(query) and "&" not in query and "=" not in query


def authorize_url(text: str) -> str | None:
    """The authorize URL the CLI printed, rejoined when the terminal wrapped it; None until it
    is complete: ended by a blank line or a space or quote after it, never by the end of what
    has been read so far (the rest may be in the next read)."""
    found = URL.search(text)
    if not found:
        return None
    ended = "\n\n" in text[found.start() :] or (
        found.end() < len(text) and text[found.end()] in " \t\"'"
    )
    # A match the terminal wrapped continues on the next line; only an
    # unwrapped match can be taken as it stands.
    wrapped = (
        found.end() < len(text)
        and text[found.end()] == "\n"
        and text[found.end() + 1 : found.end() + 2] not in ("", "\n")
    )
    if ended and not wrapped and _complete(found.group(0)):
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
    # The end counts where the rejoined URL ends: a space or a quote after
    # its last line ends it as surely as one after its first.
    ended = ended or (i < len(text) and text[i] in " \t\"'")
    return url if ended and _complete(url) else None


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
        channel.report(
            "awaiting_code",
            after=("requested", ADMITTING, "starting"),
            authorize_url=url,
            reason="",
            fenced=channel.flow,  # its write tests the slot's fence (`may_write`)
        )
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
        terminal.type(code)
        out = terminal.read_until(
            lambda t: bool(TOKEN.search(t) or REFUSED.search(t)), VERIFY_SECONDS
        )
        token = TOKEN.search(out)
        if token is None:
            # Fixed messages only: the CLI's own text could echo the code.
            raise SignInError(
                "Claude refused the code: codes are single-use and expire fast; start again"
                " and use the fresh authorize link"
                if REFUSED.search(out)
                else "claude setup-token printed no token: the code may be wrong or expired"
            )
        # Claimed before the write, conditionally: a cancel that won the race leaves the store
        # untouched, and once this holds, the API no longer cancels.
        channel.report("storing", after=("verifying",), reason="")
        (key,) = keys_of(KIND)
        try:
            # The write names the flow, so the status the API records is bound to it. A patch
            # only (the account may not read the Secret), fenced: the API server applies it
            # only while the slot's fence names this flow, so a removal or a later write of
            # the slot, or another flow's admission, refuses it however late it lands.
            store.put(
                f"{KIND}/{name}",
                {key: token.group(1).encode()},
                revision=channel.flow,
                fence=channel.flow,
            )
        except (CredentialStoreError, ValueError):
            raise SignInError(STORE_REFUSED) from None
        return "signed in: the token is stored"
    finally:
        terminal.close()


def run(
    channel: Channel, store: Any, name: str, argv: list[str], env: Mapping[str, str], **kw: Any
) -> int:
    """One sign-in and its report on the channel: 0 when the token is stored."""
    try:
        reason = sign_in(channel, store, name, argv, env, **kw)
    except (SignInError, JobsError, OSError) as error:
        message = str(error) if isinstance(error, SignInError) else type(error).__name__
        with contextlib.suppress(JobsError, SignInError):  # cancelled, or the deadline ends it
            channel.report("failed", after=ACTIVE[:-1], reason=message[:300])
        print(f"sign-in failed: {message[:300]}", flush=True)
        return 1
    with contextlib.suppress(JobsError, SignInError):  # the API finds the write by its revision
        channel.report("complete", after=("storing",), reason=reason)
    print(reason, flush=True)
    return 0


def main(argv: list[str], environ: Mapping[str, str] = os.environ) -> int:
    """`sortyard-worker sign-in claude`: SORTYARD_SIGN_IN_FLOW, SORTYARD_SIGN_IN_NAME."""
    if argv != ["claude"]:
        print("usage: sortyard-worker sign-in claude", flush=True)
        return 2
    flow, name = environ["SORTYARD_SIGN_IN_FLOW"], environ["SORTYARD_SIGN_IN_NAME"]
    client = KubeJobs.in_cluster(namespace_of(environ), environ=environ)
    command = environ.get("SORTYARD_CLAUDE_COMMAND") or "claude"
    home = environ.get("SORTYARD_SIGN_IN_HOME") or "/tmp/claude-sign-in"
    os.makedirs(home, mode=0o700, exist_ok=True)
    return run(
        Channel(client, flow),
        KubernetesCredentialStore(client, environ=environ),
        name,
        [command, "setup-token"],
        cli_env(environ, home),
    )
