"""sortyard-notify: the notification service (SY-DEC-042 (5), Build entry 3).

It delivers the API's delivery rows through the loaded channel adapters
(`sortyard.notify.dispatcher`) and takes verified answers back from them
(`sortyard.notify.inbound`, `POST /notify/<channel>`), as the `notifier`. It serves `/healthz`.

Configuration (environment and mounted files). It refuses to start, exiting 2 and naming the
cause, without a token, with a channel the loader refuses, or where the boot clock
(CLOCK_BOOTTIME, SY-DEC-042 (2).5) cannot be read; it claims nothing then.

  SORTYARD_API_URL                   required  the API's base URL, e.g. http://sortyard-api:8080
  SORTYARD_WORKSPACE                 required  the workspace the notifier token is for
  SORTYARD_NOTIFY_TOKEN_FILE         required  a file holding the notifier token
  SORTYARD_NOTIFY_CHANNELS                     the enabled channels (comma-separated)
  SORTYARD_NOTIFY_DRAINING_CHANNELS            the draining channels (comma-separated)
  SORTYARD_NOTIFY_SECRETS_DIR                  adapter secrets: <dir>/<channel>/<name>
  SORTYARD_NOTIFY_<NAME>_*                     an adapter's settings
  SORTYARD_NOTIFY_LINK                         the link a notification shows (default: the
                                               API URL's /console/)
  SORTYARD_NOTIFY_PORT                         the HTTP port (default 8080)
  SORTYARD_NOTIFY_INTERVAL_SECONDS             seconds between claims when idle (default 2)
"""

from __future__ import annotations

import argparse
import logging
import os
import pathlib
import signal
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from types import FrameType

from sortyard.notify import dispatcher as dispatching
from sortyard.notify import inbound
from sortyard.notify.loader import Channels, NotifyConfigError, load_channels
from sortyard.notify.ports import SecretReader

log = logging.getLogger("sortyard.notify")

REQUIRED = ("SORTYARD_API_URL", "SORTYARD_WORKSPACE", "SORTYARD_NOTIFY_TOKEN_FILE")


class Refused(Exception):
    """The service cannot start; the message names why."""


def _secret_reader(directory: str | None) -> Callable[[str], SecretReader]:
    def secret_for(channel: str) -> SecretReader:
        def secret(name: str) -> bytes:
            if directory is None:
                raise NotifyConfigError(
                    f"notify channel {channel!r} reads secret {name!r}, but "
                    "SORTYARD_NOTIFY_SECRETS_DIR is not set"
                )
            if not name or "/" in name or name in (".", ".."):
                raise NotifyConfigError(f"notify channel {channel!r}: bad secret name {name!r}")
            path = pathlib.Path(directory) / channel / name
            try:
                return path.read_bytes()
            except OSError as error:
                raise NotifyConfigError(
                    f"notify channel {channel!r}: secret {name!r} unreadable at {path} "
                    f"({type(error).__name__})"
                ) from None

        return secret

    return secret_for


def _token(path: str) -> str:
    try:
        token = pathlib.Path(path).read_text().strip()
    except OSError as error:
        raise Refused(
            f"the notifier token file SORTYARD_NOTIFY_TOKEN_FILE={path} cannot be read "
            f"({type(error).__name__})"
        ) from None
    if not token:
        raise Refused(f"the notifier token file SORTYARD_NOTIFY_TOKEN_FILE={path} is empty")
    return token


def build(
    env: Mapping[str, str],
) -> tuple[dispatching.Dispatcher, Channels, dispatching.NotifierApi]:
    """The dispatcher, the loaded channels and the API client, or `Refused` naming why."""
    missing = [name for name in REQUIRED if not env.get(name)]
    if missing:
        raise Refused(f"missing required setting(s): {', '.join(missing)}")
    token = _token(env["SORTYARD_NOTIFY_TOKEN_FILE"])
    try:
        clock = dispatching.boot_clock
        clock()
    except (OSError, AttributeError, ValueError) as error:
        raise Refused(
            f"the boot clock (CLOCK_BOOTTIME) cannot be read: {type(error).__name__}: {error}"
        ) from None
    try:
        channels = load_channels(env, _secret_reader(env.get("SORTYARD_NOTIFY_SECRETS_DIR")))
    except NotifyConfigError as error:
        raise Refused(f"the notify channels cannot be loaded: {error}") from None
    api = dispatching.NotifierApi(env["SORTYARD_API_URL"], env["SORTYARD_WORKSPACE"], lambda: token)
    link = env.get("SORTYARD_NOTIFY_LINK") or env["SORTYARD_API_URL"].rstrip("/") + "/console/"
    return dispatching.Dispatcher(api, channels, link=link, clock=clock), channels, api


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sortyard-notify", description=__doc__.split("\n")[0])
    parser.add_argument("--once", action="store_true", help="claim and deliver once, then exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    env = dict(os.environ)
    try:
        dispatcher, channels, api = build(env)
        interval = float(env.get("SORTYARD_NOTIFY_INTERVAL_SECONDS") or 2)
        port = int(env.get("SORTYARD_NOTIFY_PORT") or 8080)
    except (Refused, ValueError) as error:
        print(f"sortyard-notify: refusing to start: {error}", file=sys.stderr)
        return 2
    if args.once:
        try:
            dispatcher.tick()
        except dispatching.ApiError as error:
            print(f"sortyard-notify: {error}", file=sys.stderr)
            return 1
        return 0
    made = inbound.server(channels, api, "0.0.0.0", port)
    inbound.serve_in_background(made)
    stop = threading.Event()

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("received signal %d, stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log.info("delivering on %s", sorted(channels.enabled))
    try:
        dispatcher.run(stop, interval)
    finally:
        made.shutdown()
        made.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
