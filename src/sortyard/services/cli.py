"""`sortyard`: the operator's command line for an item's work (owner intent I123).

    sortyard logs ITEM [--dispatch N] [--follow] [--every SECONDS]

`logs` prints the log of one dispatch of the item's worker Job (a build, a fix or a review), as
the kernel kept it, masked: by default the item's latest dispatch that has a log. With `--follow`
it keeps reading while the Job runs and prints each line as it is kept, and exits once the Job has
ended and its last line is printed. Without it, it prints what is kept now and exits. Each line is
printed as `<time> <container>: <text>`.

It is a client of the public API (`getItemLog`) and of nothing else, configured as
`sortyard-backlog` is: `SORTYARD_URL` is the API base, `SORTYARD_WORKSPACE` the workspace and
`SORTYARD_TOKEN` the bearer token, which is sent only to that base and never printed.

Exit codes: 0 ok, 1 when the API refused (or could not be reached), 2 for usage.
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


def follow_log(
    client: Client,
    item: str,
    dispatch: int | None,
    *,
    follow: bool,
    every: float,
    emit: Callable[[str], None],
    sleep: Callable[[float], Any] = time.sleep,
) -> int:
    """Print the dispatch's log from its first line; following, until it is complete."""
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
        if answer["complete"] or not follow:
            return OK
        if not answer["lines"]:
            sleep(every)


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
    if args.dispatch is not None and args.dispatch < 1:
        emit("sortyard: --dispatch is a dispatch number, from 1", err_stream)
        return USAGE
    client = Client(env["URL"], env["WORKSPACE"], token)
    try:
        return follow_log(
            client, args.item, args.dispatch, follow=args.follow, every=args.every, emit=emit
        )
    except Refused as refused:
        emit("\n".join(refused.lines()), err_stream)
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
