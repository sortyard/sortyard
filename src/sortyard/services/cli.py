"""`sortyard`: the operator's command line for an item's work (owner intent I123).

    sortyard logs ITEM [--dispatch N] [--follow] [--every SECONDS]
    sortyard auth whoami

`logs` prints the log of one dispatch of the item's worker Job (a build, a fix or a review), as
the kernel kept it, masked: by default the dispatch the API names (the item's open build, fix or
review, before its first line too; else its latest dispatch with a log). Without `--follow` it
prints all that is kept now and exits. With it, it keeps reading while the Job runs and prints
each line as it is kept, and exits once the Job has ended and its last line is printed; or, when
the Job or its pod was gone before its last lines could be read, says so and exits 3. Each line
is printed as `<time> <container>: <text>`.

`auth whoami` prints the identity the caller authenticated as (`getSession`): its workspace,
role and actor, and, for a signed-in person, the sign-in values first-owner redemption compares
(SY-DEC-028 (4).3) — the issuer and subject their principal is keyed by and their email — so a
declarer can name the right `--issuer` and `--email` or `--subject`. An operator or
service-account token names no sign-in principal, and says so. Read-only; nothing secret, never
the token.

Both are clients of the public API (`getItemLog`, `getSession`) and of nothing else, configured
as `sortyard-backlog` is: `SORTYARD_URL` is the API base, `SORTYARD_WORKSPACE` the workspace and
`SORTYARD_TOKEN` the bearer token, which is sent only to that base and never printed.

Exit codes: 0 ok, 1 when the API refused (or could not be reached), 2 for usage, 3 when a
followed log ended incomplete.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.parse
from collections.abc import Callable, Sequence
from typing import Any, TextIO

from sortyard.services.backlog import OK, REFUSED, USAGE, Client, Refused, quote

#: Seconds between two reads of a followed log.
EVERY = 2.0
#: A followed log ended with its source gone before its last lines were read.
INCOMPLETE = 3


def follow_log(
    client: Client,
    item: str,
    dispatch: int | None,
    *,
    follow: bool,
    every: float,
    emit: Callable[[str], None],
    emit_error: Callable[[str], None] = print,
    sleep: Callable[[float], Any] = time.sleep,
) -> int:
    """Print the dispatch's log from its first line: all of it kept now, or, following, until
    it has ended (`INCOMPLETE` when it ended without its last lines)."""
    after = 0
    while True:
        query = {"after": str(after)} | ({"dispatch": str(dispatch)} if dispatch else {})
        path = f"/items/{quote(item)}/log?{urllib.parse.urlencode(query)}"
        answer = client.call("GET", path)[1]
        if dispatch is None and answer.get("dispatch") is not None:
            dispatch = int(answer["dispatch"])  # the latest when asked: follow that one
        for line in answer["lines"]:
            emit(f"{line['at']} {line['container']}: {line['text']}")
        after = int(answer["next"])
        if answer.get("incomplete"):
            if follow:
                emit_error(
                    f"sortyard: the log of dispatch {dispatch} of {item} ended incomplete: its Job"
                    " or pod was gone before its last lines could be read"
                )
                return INCOMPLETE
            return OK
        if answer["complete"] or (not follow and not answer["lines"]):
            return OK  # the end, or (not following) all that is kept now
        if follow and not answer["lines"]:
            sleep(every)


def whoami(client: Client, emit: Callable[[str], None]) -> int:
    """`auth whoami`: the identity the caller authenticated as (`getSession`), read-only. Prints
    the workspace, role and actor, and, for a signed-in person, the sign-in values first-owner
    redemption compares (issuer, subject, email). Nothing secret, never the token."""
    # getSession lives outside /v1/workspaces/{workspace_id}: it takes the workspace from the
    # token. The request goes to the bare base, not the client's workspace-scoped prefix.
    answer = client.call_raw("GET", "/v1/session")[1]
    emit(f"workspace: {answer['workspace_id']}")
    emit(f"role: {answer['role']}")
    actor = answer.get("actor") or {}
    emit(f"actor: {actor.get('kind', '?')} {actor.get('id', '?')}")
    identity = answer.get("identity")
    if identity is None:
        emit(
            "identity: none — this token names no sign-in principal (an operator or "
            "service-account token); first-owner redemption compares a signed-in person's identity"
        )
    else:
        emit(f"issuer: {identity['issuer']}")
        emit(f"subject: {identity['subject']}")
        emit(f"email: {identity.get('email') or '(none)'}")
    return OK


class _Parser(argparse.ArgumentParser):
    """Usage errors echo arguments: a token passed by mistake is masked there too."""

    def _print_message(self, message: str, file: Any = None) -> None:
        token = os.environ.get("SORTYARD_TOKEN", "")
        super()._print_message(message.replace(token, "[token]") if token else message, file)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="sortyard", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    logs = commands.add_parser("logs", help="print an item's worker Job log")
    logs.add_argument("item")
    logs.add_argument("--dispatch", type=int, metavar="N", help="the dispatch (default: latest)")
    logs.add_argument("--follow", "-f", action="store_true", help="keep reading until it ends")
    logs.add_argument(
        "--every", type=float, default=EVERY, metavar="SECONDS", help=argparse.SUPPRESS
    )
    auth = commands.add_parser("auth", help="identity commands")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    auth_commands.add_parser("whoami", help="print the identity the caller authenticated as")
    return parser


def main(
    argv: Sequence[str] | None = None, stdout: TextIO | None = None, stderr: TextIO | None = None
) -> int:
    out_stream, err_stream = stdout or sys.stdout, stderr or sys.stderr
    args = _parser().parse_args(argv)
    env = {name: os.environ.get(f"SORTYARD_{name}", "") for name in ("URL", "WORKSPACE", "TOKEN")}
    token = env["TOKEN"]

    def emit(line: str, stream: TextIO = out_stream) -> None:
        print(line.replace(token, "[token]") if token else line, file=stream, flush=True)

    missing = [f"SORTYARD_{name}" for name, value in env.items() if not value]
    if missing:
        emit(f"sortyard: set {', '.join(missing)}", err_stream)
        return USAGE
    client = Client(env["URL"], env["WORKSPACE"], token)
    try:
        if args.command == "auth":
            return whoami(client, emit)
        if args.dispatch is not None and args.dispatch < 1:
            emit("sortyard: --dispatch is a dispatch number, from 1", err_stream)
            return USAGE
        return follow_log(
            client,
            args.item,
            args.dispatch,
            follow=args.follow,
            every=args.every,
            emit=emit,
            emit_error=lambda line: emit(line, err_stream),
        )
    except Refused as refused:
        emit("\n".join(refused.lines()), err_stream)
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
