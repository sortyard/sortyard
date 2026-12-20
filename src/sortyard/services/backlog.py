"""`sortyard-backlog`: the backlog's command line (SORTYARD-275; DECISIONS.md SY-DEC-021).

    sortyard-backlog add FILE...
    sortyard-backlog list --project P [--state open|admitted|dropped]
    sortyard-backlog unpickable --project P
    sortyard-backlog show ID
    sortyard-backlog rank ID (--before X | --after X | --top | --bottom)
    sortyard-backlog admit ID [--lane L] [--repository R] [--base B] [--risk-tier T] [--need N]...
    sortyard-backlog drop ID --reason TEXT

`--json` (before the command) prints the API's answers as JSON instead, for agents.

It is a client of the public API (`spec/openapi.json`) and of nothing else, as any operator tool
could be: `SORTYARD_URL` is the API base (`http://127.0.0.1:8080`), `SORTYARD_WORKSPACE` the
workspace and `SORTYARD_TOKEN` the bearer token. The token is sent only to that base (no redirect
is followed) and is never printed: everything written to standard output or standard error has it
masked, an error body that echoes the request's headers included.

An entry FILE is TOML (`.toml`) or YAML (anything else) with `id`, `project`, `title` and `spec`,
and optionally `lane`, `repository`, `base`, `risk_tier`, `blocked_by` and `source`.

`unpickable` is the one-time report of sy-backlog-refuses-unpickable: the project's entries
whose spec names no runner, in every state, parked ones included (each line shows its state;
`--json` its spec), which no feeder admits (the backlog refuses new ones unless parked). It
changes nothing: give an open one a runner (`spec.runner`) or park it (`spec.parked`), or drop
it.

Exit codes: 0 ok, 1 when the API refused (or could not be reached), 2 for usage.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from typing import Any, TextIO

import yaml

OK, REFUSED, USAGE = 0, 1, 2


class Refused(Exception):
    """The API answered a status other than 2xx, a redirect included (or did not answer)."""

    def __init__(self, status: int, body: Any) -> None:
        super().__init__(status)
        self.status = status
        self.body = body

    def lines(self) -> list[str]:
        body = self.body
        if not isinstance(body, dict):
            return [f"{self.status}: {body}"]
        code = body.get("reason_code") or body.get("title", "")
        head = f"{self.status} {code}: {body.get('detail', body.get('title', ''))}"
        return [head, *(f"  {reason}" for reason in body.get("reasons", []))]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # a redirect would carry the token to wherever it points


class Client:
    def __init__(self, base: str, workspace: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.prefix = f"{self.base}/v1/workspaces/{quote(workspace)}"
        self.token = token
        self.opener = urllib.request.build_opener(_NoRedirect)

    def call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        return self._request(self.prefix + path, method, body)

    def call_raw(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        """A call to a base-relative path, outside the workspace prefix (`getSession`, which
        takes its workspace from the token)."""
        return self._request(self.base + path, method, body)

    def _request(self, url: str, method: str, body: Any = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            try:
                with self.opener.open(req, timeout=30) as resp:
                    status, raw = resp.status, resp.read()
            except urllib.error.HTTPError as err:  # a redirect too: none is followed
                status, raw = err.code, err.read()
        except (OSError, http.client.HTTPException) as err:  # IncompleteRead is one
            raise Refused(0, f"no whole answer from the API: {err!r}") from None
        try:
            answer = json.loads(raw) if raw else None
        except ValueError:
            answer = raw.decode(errors="replace")
        if not 200 <= status < 300:
            raise Refused(status, answer)
        return status, answer


def quote(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def entry_line(position: int, entry: dict[str, Any]) -> str:
    line = (
        f"{position:>4}  {entry['id']}  {entry['state']}  {entry['lane'] or '-'}  {entry['title']}"
    )
    return f"{line}  [item {entry['item_state']}]" if entry.get("item_state") else line


def read_entry(path: str) -> dict[str, Any]:
    text = pathlib.Path(path).read_text()
    doc = tomllib.loads(text) if path.endswith(".toml") else yaml.safe_load(text)
    if not isinstance(doc, dict) or "project" not in doc:
        raise ValueError("an entry is a mapping with id, project, title and spec")
    body = {("project_id" if key == "project" else key): value for key, value in doc.items()}
    json.dumps(body)  # a TOML or YAML date is not JSON: TypeError, refused for this file alone
    return body


def run(args: argparse.Namespace, client: Client, out: list[str]) -> int:
    """Carry out one command, appending what it prints to `out`; raises Refused."""
    asked = args.json
    if args.command == "add":
        worst, results = OK, []
        for path in args.files:
            try:
                body = read_entry(path)
            except (OSError, ValueError, TypeError, yaml.YAMLError) as err:
                worst = USAGE
                results.append({"file": path, "error": str(err)})
                out.append(f"{path}: unreadable: {err}")
                continue
            try:
                status, entry = client.call("POST", "/backlog", body)
            except Refused as refused:
                worst = max(worst, REFUSED)
                results.append({"file": path, "status": refused.status, "refusal": refused.body})
                out.append(f"{path}: refused {' '.join(refused.lines())}")
                continue
            result = "created" if status == 201 else "same"
            results.append({"file": path, "result": result, "entry": entry})
            out.append(f"{path}: {result} {entry['id']}")
        if asked:
            out[:] = [json.dumps(results, indent=2)]
        return worst
    if args.command in ("list", "unpickable"):
        entries: list[dict[str, Any]] = []
        query = {"state": args.state} if args.command == "list" and args.state else {}
        while True:
            path = f"/projects/{quote(args.project)}/backlog?{urllib.parse.urlencode(query)}"
            page = client.call("GET", path)[1]
            entries += page["items"]
            if not page.get("next_cursor"):
                break
            query["cursor"] = page["next_cursor"]
        if args.command == "unpickable":
            # Every entry with no runner, whatever its state or parking: the inventory.
            entries = [each for each in entries if not _has_runner(each["spec"] or {})]
        if asked:
            out.append(json.dumps(entries, indent=2))
        else:
            out += [entry_line(n, each) for n, each in enumerate(entries, 1)]
        return OK
    eid = quote(args.id)
    answer: Any
    if args.command == "show":
        answer = client.call("GET", f"/backlog/{eid}")[1]
    elif args.command == "rank":
        where = {"to": "top"} if args.top else {"to": "bottom"} if args.bottom else {}
        where = where or ({"before": args.before} if args.before else {"after": args.after})
        answer = client.call("POST", f"/backlog/{eid}/rank", where)[1]
        if not asked:
            out.append(f"ranked {answer['id']}")
            return OK
    elif args.command == "admit":
        names = ("lane", "repository", "base", "risk_tier", "needs")
        body = {name: getattr(args, name) for name in names if getattr(args, name) is not None}
        answer = client.call("POST", f"/backlog/{eid}/admit", body)[1]
        answer = answer if asked else answer["item"]
    else:
        answer = client.call("POST", f"/backlog/{eid}/drop", {"reason": args.reason})[1]
        if not asked:
            out.append(f"dropped {answer['id']}")
            return OK
    text = json.dumps(answer, indent=2) if asked else yaml.safe_dump(answer, sort_keys=False)
    out.append(text.rstrip("\n"))
    return OK


class _Parser(argparse.ArgumentParser):
    """Usage errors echo arguments: a token passed by mistake is masked there too."""

    def _print_message(self, message: str, file: Any = None) -> None:
        token = os.environ.get("SORTYARD_TOKEN", "")
        super()._print_message(message.replace(token, "[token]") if token else message, file)


def _has_runner(spec: dict[str, Any]) -> bool:
    runner = spec.get("runner")
    return isinstance(runner, str) and bool(runner.strip())


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="sortyard-backlog", description=__doc__.split("\n")[0])
    parser.add_argument("--json", action="store_true", help="print the API's answers as JSON")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", help="create entries from TOML or YAML files")
    add.add_argument("files", nargs="+", metavar="FILE")
    listing = commands.add_parser("list", help="a project's entries in rank order")
    listing.add_argument("--project", required=True)
    listing.add_argument("--state", choices=("open", "admitted", "dropped"))
    unpickable = commands.add_parser(
        "unpickable",
        help="a project's entries with no spec.runner, any state (a report; changes nothing)",
    )
    unpickable.add_argument("--project", required=True)
    commands.add_parser("show", help="one entry as YAML").add_argument("id")
    rank = commands.add_parser("rank", help="move an open entry")
    rank.add_argument("id")
    where = rank.add_mutually_exclusive_group(required=True)
    where.add_argument("--before", metavar="X")
    where.add_argument("--after", metavar="X")
    where.add_argument("--top", action="store_true")
    where.add_argument("--bottom", action="store_true")
    admit = commands.add_parser(
        "admit", help="admit an open entry as the item of its id (a fresh one if that id ended)"
    )
    admit.add_argument("id")
    admit.add_argument("--lane")
    admit.add_argument("--repository")
    admit.add_argument("--base")
    admit.add_argument("--risk-tier", dest="risk_tier")
    admit.add_argument("--need", dest="needs", action="append", metavar="N")
    drop = commands.add_parser("drop", help="drop an open entry")
    drop.add_argument("id")
    drop.add_argument("--reason", required=True)
    return parser


def main(
    argv: Sequence[str] | None = None, stdout: TextIO | None = None, stderr: TextIO | None = None
) -> int:
    out_stream, err_stream = stdout or sys.stdout, stderr or sys.stderr
    args = _parser().parse_args(argv)
    env = {name: os.environ.get(f"SORTYARD_{name}", "") for name in ("URL", "WORKSPACE", "TOKEN")}
    token = env["TOKEN"]

    def emit(lines: list[str], stream: TextIO) -> None:
        for line in lines:
            print(line.replace(token, "[token]") if token else line, file=stream)

    missing = [f"SORTYARD_{name}" for name, value in env.items() if not value]
    if missing:
        emit([f"sortyard-backlog: set {', '.join(missing)}"], err_stream)
        return USAGE
    out: list[str] = []
    try:
        code = run(args, Client(env["URL"], env["WORKSPACE"], token), out)
    except Refused as refused:
        emit(out, out_stream)
        body = json.dumps(refused.body) if args.json else "\n".join(refused.lines())
        emit([body], err_stream)
        return REFUSED
    emit(out, out_stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
