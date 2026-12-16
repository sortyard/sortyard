"""A test harness command for the conformance runs (sortyard.harness.conformance).

Usage: fake_harness.py [--commit NAME] [--stats JSON] [--say LINE] [--exit STATUS] [--fds FILE]

It reads the brief from standard input, then, in this order: commits a file NAME in the clone
it runs in, writes JSON to the file SORTYARD_STATS_FILE names, prints LINE (its answer's last
line), and exits STATUS (0 by default). With --fds it first writes to FILE the descriptors it
holds open beyond the standard three and whether its environment names the conformance
descriptor, so a test sees what it could reach.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--commit")
    parser.add_argument("--stats")
    parser.add_argument("--say")
    parser.add_argument("--exit", type=int, default=0)
    parser.add_argument("--fds")
    args = parser.parse_args()
    if args.fds:
        held = sorted(int(fd) for fd in os.listdir("/proc/self/fd") if int(fd) > 2)
        named = "SORTYARD_CONFORMANCE_FD" in os.environ
        pathlib.Path(args.fds).write_text(json.dumps({"fds": held, "named": named}))
    sys.stdin.read()
    if args.commit:
        pathlib.Path(args.commit).write_text(f"{args.commit}\n")
        ident = ["-c", "user.name=fake harness", "-c", "user.email=fake@example.invalid"]
        subprocess.run(["git", "add", args.commit], check=True)
        subprocess.run(["git", *ident, "commit", "--quiet", "-m", args.commit], check=True)
    if args.stats is not None:
        pathlib.Path(os.environ["SORTYARD_STATS_FILE"]).write_text(args.stats)
    print("fake harness ran", flush=True)
    if args.say is not None:
        print(args.say, flush=True)
    return int(args.exit)


if __name__ == "__main__":
    sys.exit(main())
