"""`sortyard-release`: the release side's command line.

    sortyard-release probe --product walwarden --commit SHA
    sortyard-release probe --product walwarden --site web --base-url URL --commit SHA
    sortyard-release probe --contract FILE [--site NAME] [--base-url URL] --commit SHA

Every probe names the candidate commit (`--commit`, the full sha): every site probed must serve
it. `probe` prints one JSON result (`prober.Result.to_dict`) on standard output and exits 0 only on
`pass`; `fail` and `fail-empty` exit 1, and so does a contract or target that cannot be used
(printed as `fail-empty` with the reason). A command line that does not parse exits 2.

    sortyard-release queue [--once]

runs the release queue (`service.py`, SY-V3-RELEASE-QUEUE): the release workflow's worker and
the watcher that signals merges to it, configured from the environment (see `service.py`).
"""

from __future__ import annotations

import argparse
import pathlib
import sys
from collections.abc import Sequence

from sortyard.release import contract as contracts
from sortyard.release import service
from sortyard.release.prober import PASS, Result, probe, targets
from sortyard.release.web import HttpSite


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sortyard-release")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("probe", help="check a product's sites against its contract")
    which = run.add_mutually_exclusive_group(required=True)
    which.add_argument("--product", help="a shipped contract (src/sortyard/release/contracts)")
    which.add_argument("--contract", type=pathlib.Path, help="a contract file")
    run.add_argument("--site", help="one site of the contract (needed with --base-url)")
    run.add_argument("--base-url", help="probe the site here instead of at its live URL")
    run.add_argument(
        "--commit", required=True, help="the candidate's full sha, which every site must serve"
    )
    run.add_argument("--timeout", type=float, default=15.0, help="seconds per request")
    queue = commands.add_parser("queue", help="run the release queue's worker and watcher")
    queue.add_argument("--once", action="store_true", help="start, signal once and exit")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "queue":
        return service.main(["--once"] if args.once else [])
    product = args.product or str(args.contract)
    try:
        contract = (
            contracts.load(args.product) if args.product else contracts.load_file(args.contract)
        )
        chosen = targets(contract, args.site, args.base_url)
    except ValueError as error:  # ContractError is one
        result = Result(product, args.commit, (), error=str(error))
    else:
        result = probe(contract, HttpSite(timeout=args.timeout), chosen, commit=args.commit)
    print(result.to_json())
    return 0 if result.verdict == PASS else 1


if __name__ == "__main__":
    sys.exit(main())
