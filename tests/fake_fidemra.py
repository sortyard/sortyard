"""A strict fake of Fidemra's approved Team Memory read, served over real HTTP.

It serves `listApprovedTeamMemory` only, held to the vendored fragment
(`tests/contracts/fidemra/fragment.json`):

- a request to any other path or method, a query parameter the operation does not document,
  a parameter its schema refuses, or a missing or wrong bearer is refused (401 for the bearer)
  and kept in `violations`;
- every page it is given to serve is checked against `ApprovedTeamMemoryPage` before it is
  sent; one that does not match is kept in `violations` too, unless the test says it means to
  send it (`invalid=True`: to see the port refuse it).

`verify()` fails on any violation. `requests` keeps each request it saw (path, query, the
Authorization header), for a test to look at what the port sent.
"""

from __future__ import annotations

import json
import pathlib
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from jsonschema import Draft202012Validator, FormatChecker  # type: ignore[import-untyped]

FRAGMENT = pathlib.Path(__file__).parent / "contracts" / "fidemra" / "fragment.json"
PATH = "/api/v1/teams/{teamSlug}/memory"
PREFIX, SUFFIX = "/api/v1/teams/", "/memory"


class Contract:
    """The fragment, as the fake checks it."""

    def __init__(self) -> None:
        self.document = json.loads(FRAGMENT.read_text())
        self.operation = self.document["paths"][PATH]["get"]
        assert self.operation["operationId"] == "listApprovedTeamMemory"
        self.parameters = {p["name"]: p for p in self.operation["parameters"]}

    def validator(self, ref: str) -> Draft202012Validator:
        schema = {"$ref": ref, "components": self.document["components"]}
        return Draft202012Validator(schema, format_checker=FormatChecker())

    def request_errors(self, team: str, query: list[tuple[str, str]]) -> list[str]:
        errors: list[str] = []
        names = [name for name, _ in query]
        for name in names:
            param = self.parameters.get(name)
            if param is None or param["in"] != "query":
                errors.append(f"undocumented query parameter {name!r}")
        if len(set(names)) != len(names):
            errors.append("a query parameter given twice")
        given = {"teamSlug": team, **dict(query)}
        for name, value in given.items():
            param = self.parameters.get(name)
            if param is None:
                continue
            schema = param["schema"]
            typed: Any = value
            if schema.get("type") == "integer":
                try:
                    typed = int(value)
                except ValueError:
                    errors.append(f"{name} is not an integer")
                    continue
            checker = Draft202012Validator(schema, format_checker=FormatChecker())
            for error in checker.iter_errors(typed):
                errors.append(f"{name}: {error.message}")
        return errors

    def response_errors(self, status: int, body: Any) -> list[str]:
        response = self.operation["responses"].get(str(status))
        if response is None:
            return [f"undocumented status {status}"]
        ref = response["content"]["application/json"]["schema"]["$ref"]
        return [e.message for e in self.validator(ref).iter_errors(body)]


@dataclass
class Answer:
    """What the fake answers one request with: a status and body, or a dropped connection."""

    status: int = 200
    body: Any = None
    drop: bool = False
    invalid: bool = False  # sent although the contract refuses it (the test means it)
    headers: dict[str, str] = field(default_factory=dict)  # sent besides Content-Type


@dataclass
class FakeFidemra:
    """The fake. `pages[(team, project)]` are the pages it serves, joined by their cursors
    (`page`); `answers` replaces the next replies, in order, with what a test gives."""

    token: str = "fidemra-memory-read-token"
    pages: dict[tuple[str, str], list[dict[str, Any]]] = field(default_factory=dict)
    answers: list[Answer] = field(default_factory=list)
    requests: list[dict[str, Any]] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    contract: Contract = field(default_factory=Contract)
    url: str = ""
    delay: float = 0.0  # seconds before each reply (a slow Fidemra)

    def serve(
        self, team: str, project: str, *pages: Sequence[Mapping[str, Any]], truncated: bool = False
    ) -> None:
        """Serve these pages of entries for the team and project, each but the last ending in
        a cursor to the next; the last page's `truncated` is as given."""
        served = []
        for n, entries in enumerate(pages):
            last = n == len(pages) - 1
            page: dict[str, Any] = {"entries": [dict(e) for e in entries]}
            if not last:  # a terminal page leaves nextCursor out
                page["nextCursor"] = f"cursor-{n + 1}"
            served.append({**page, "truncated": truncated if last else False})
        self.pages[(team, project)] = served

    def verify(self) -> None:
        assert not self.violations, self.violations

    def answer(self, path: str, query: list[tuple[str, str]], auth: str | None) -> Answer:
        self.requests.append({"path": path, "query": query, "authorization": auth})
        if not path.startswith(PREFIX) or not path.endswith(SUFFIX):
            self.violations.append(f"undocumented path {path}")
            return Answer(404, {"error": "not found"})
        team = unquote(path[len(PREFIX) : -len(SUFFIX)])
        errors = self.contract.request_errors(team, query)
        if errors:
            self.violations += errors
            return Answer(400, {"error": "bad request"})
        if auth != f"Bearer {self.token}":
            self.violations.append("a request without the memory:read bearer")
            return Answer(401, {"error": "unauthorized"})
        if self.answers:
            return self.answers.pop(0)
        given = dict(query)
        pages = self.pages.get((team, given.get("project", "")))
        if pages is None:
            return Answer(200, {"entries": [], "truncated": False})
        cursor = given.get("cursor")
        index = 0 if cursor is None else int(cursor.removeprefix("cursor-"))
        return Answer(200, pages[index])

    @contextmanager
    def running(self) -> Iterator[FakeFidemra]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                query = parse_qsl(parts.query, keep_blank_values=True)
                reply = fake.answer(parts.path, query, self.headers.get("Authorization"))
                self._send(reply)

            def _refuse(self) -> None:
                fake.violations.append(f"undocumented method {self.command}")
                self._send(Answer(405, {"error": "method"}, invalid=True))

            do_POST = do_PUT = do_PATCH = do_DELETE = _refuse

            def _send(self, reply: Answer) -> None:
                time.sleep(fake.delay)
                if reply.drop:
                    self.close_connection = True
                    self.wfile.flush()
                    self.connection.shutdown(2)
                    return
                if not reply.invalid:
                    fake.violations += fake.contract.response_errors(reply.status, reply.body)
                data = json.dumps(reply.body).encode()
                self.send_response(reply.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            yield self
        finally:
            server.shutdown()
            server.server_close()


def entry(n: int, published: str, **overrides: Any) -> dict[str, Any]:
    """An approved lesson as Fidemra gives it."""
    return {
        "memoryId": f"mem-{n}",
        "kind": "gotcha",
        "title": f"Lesson {n}",
        "lesson": f"What lesson {n} teaches.",
        "applicability": "Python services",
        "project": "sortyard",
        "publishedAt": published,
        "sourceUpdatedAt": published,
        "sourceId": f"source-{n}",
        "sourceRefs": [{"type": "issue", "id": f"SRC-{n}"}],
        **overrides,
    }
