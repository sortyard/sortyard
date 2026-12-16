"""CASE 1-2 of sy-brief-fidemra-lessons: the Fidemra port against the strict fake held to the
vendored fragment (`tests/contracts/fidemra`)."""

from __future__ import annotations

import ast
import json
import pathlib
import time
from typing import Any

import pytest

from sortyard.memory.fidemra import LOOKUP_SECONDS, PAGE_CAP, Fidemra, Lesson, MemoryUnavailable
from tests.fake_fidemra import FRAGMENT, Answer, FakeFidemra, entry

TEAM, PROJECT = "noncelogic", "sortyard"


def port(fake: FakeFidemra, **options: Any) -> Fidemra:
    return Fidemra(fake.url, lambda: fake.token, timeout=5.0, **options)


def test_the_fragment_names_its_source_and_holds_the_one_read() -> None:
    readme = (FRAGMENT.parent / "README.md").read_text()
    assert "noncelogic/fidemra" in readme and "walwarden.v1.json" in readme
    assert "4d3ca00d381269a2e6a5fd903333f6afc934ce7d" in readme
    document = json.loads(FRAGMENT.read_text())
    (path,) = document["paths"]
    assert path == "/api/v1/teams/{teamSlug}/memory"
    assert set(document["paths"][path]) == {"get"}  # read-only: nothing that writes
    operation = document["paths"][path]["get"]
    assert operation["operationId"] == "listApprovedTeamMemory"
    assert operation["security"] == [{"bearer": ["memory:read"]}]
    assert "ApprovedTeamMemoryPage" in document["components"]["schemas"]


def test_case_1_both_pages_are_read_with_the_bearer_team_and_project() -> None:
    first = [entry(1, "2026-12-01T10:00:00Z"), entry(2, "2026-12-02T10:00:00+00:00")]
    second = [entry(3, "2026-11-30T09:00:00Z", kind="workflow", applicability="")]
    fake = FakeFidemra()
    fake.serve(TEAM, PROJECT, first, second)
    with fake.running():
        lessons = port(fake).list_approved(TEAM, PROJECT, limit=2)
    fake.verify()
    assert lessons == [
        Lesson("mem-1", "gotcha", "Lesson 1", "What lesson 1 teaches.", "Python services",
               "2026-12-01T10:00:00Z"),
        Lesson("mem-2", "gotcha", "Lesson 2", "What lesson 2 teaches.", "Python services",
               "2026-12-02T10:00:00+00:00"),
        Lesson("mem-3", "workflow", "Lesson 3", "What lesson 3 teaches.", "",
               "2026-11-30T09:00:00Z"),
    ]  # fmt: skip
    assert len(fake.requests) == 2
    for seen in fake.requests:
        assert seen["authorization"] == f"Bearer {fake.token}"
        assert seen["path"] == f"/api/v1/teams/{TEAM}/memory"
        assert dict(seen["query"])["project"] == PROJECT
        assert dict(seen["query"])["limit"] == "2"
    assert "cursor" not in dict(fake.requests[0]["query"])
    assert dict(fake.requests[1]["query"])["cursor"] == "cursor-1"


@pytest.mark.parametrize(
    "broken",
    [
        {"entries": [{k: v for k, v in entry(1, "2026-12-01T10:00:00Z").items() if k != "lesson"}],
         "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z", kind="rumour")], "truncated": False},
        {"entries": [entry(1, "yesterday")], "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z")], "nextCursor": "c" * 1025,
         "truncated": False},
        {"entries": "none", "truncated": False},
        {"entries": [], "truncated": "no"},
        {"entries": [entry(1, "2026-12-01T10:00:00Z", kind=["gotcha"])], "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z", kind={"a": 1})], "truncated": False},
        {"entries": [{k: v for k, v in entry(1, "2026-12-01T10:00:00Z").items()
                      if k != "sourceRefs"}], "truncated": False},
        {"entries": [{k: v for k, v in entry(1, "2026-12-01T10:00:00Z").items()
                      if k != "sourceId"}], "truncated": False},
        {"entries": [entry(n, "2026-12-01T10:00:00Z") for n in range(51)], "truncated": False},
        {"entries": [entry(1, "2026-12-01 10:00:00Z")], "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z")], "nextCursor": None, "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z", sourceRefs=[])], "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z", sourceRefs=[{"id": n} for n in range(9)])],
         "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z", sourceRefs=["SRC-1"])], "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z", sourceRefs=[{}])], "truncated": False},
        {"entries": [entry(1, "2026-12-01T10:00:00Z", kind="pitfall")], "truncated": False},
    ],
    ids=["no-lesson", "kind-enum", "timestamp", "cursor-too-long", "entries", "truncated",
         "kind-array", "kind-object", "no-sourceRefs", "no-sourceId", "over-a-page",
         "not-rfc3339", "null-nextCursor", "empty-sourceRefs", "nine-sourceRefs",
         "sourceRef-not-structured", "sourceRef-empty", "kind-unpublished"],
)  # fmt: skip
def test_case_2_a_page_the_fragment_does_not_allow_is_refused(broken: dict[str, Any]) -> None:
    fake = FakeFidemra()
    fake.answers.append(Answer(200, broken, invalid=True))
    assert (
        fake.contract.response_errors(200, broken)
        or "yesterday" in json.dumps(broken)
        or (
            "2026-12-01 10:00:00Z" in json.dumps(broken)  # FormatChecker without rfc3339-validator
        )
    )
    with fake.running(), pytest.raises(MemoryUnavailable):
        port(fake).list_approved(TEAM, PROJECT)
    fake.verify()


@pytest.mark.parametrize("status", [401, 403, 404, 503])
def test_case_2_an_http_error_is_unavailable(status: int) -> None:
    fake = FakeFidemra()
    fake.answers.append(Answer(status, {"error": "no"}))
    with fake.running(), pytest.raises(MemoryUnavailable) as raised:
        port(fake).list_approved(TEAM, PROJECT)
    fake.verify()
    assert fake.token not in str(raised.value)


def test_case_2_a_wrong_token_is_a_401_and_unavailable() -> None:
    fake = FakeFidemra()
    with fake.running(), pytest.raises(MemoryUnavailable):
        Fidemra(fake.url, lambda: "not-the-token").list_approved(TEAM, PROJECT)
    assert fake.violations == ["a request without the memory:read bearer"]


def test_case_2_a_dropped_connection_or_nobody_there_is_unavailable() -> None:
    fake = FakeFidemra()
    fake.answers.append(Answer(drop=True))
    with fake.running(), pytest.raises(MemoryUnavailable):
        port(fake).list_approved(TEAM, PROJECT)
    fake.verify()
    with pytest.raises(MemoryUnavailable):  # the fake has stopped: the connection is refused
        port(fake).list_approved(TEAM, PROJECT)


def test_an_incomplete_read_is_unavailable_and_returns_nothing() -> None:
    """Design requirement: a cursor left at the page cap, or a truncated page with no cursor,
    is an incomplete lookup, never a newest-first list."""
    fake = FakeFidemra()
    pages = [[entry(n, "2026-12-01T10:00:00Z")] for n in range(PAGE_CAP + 1)]
    fake.serve(TEAM, PROJECT, *pages)
    with fake.running(), pytest.raises(MemoryUnavailable):
        port(fake).list_approved(TEAM, PROJECT)
    assert len(fake.requests) == PAGE_CAP
    fake.verify()
    cut = FakeFidemra()
    cut.serve(TEAM, PROJECT, [entry(1, "2026-12-01T10:00:00Z")], truncated=True)
    with cut.running(), pytest.raises(MemoryUnavailable):
        port(cut).list_approved(TEAM, PROJECT)
    cut.verify()
    whole = FakeFidemra()  # the cap itself, ending on a terminal page, is whole
    whole.serve(TEAM, PROJECT, *pages[:PAGE_CAP])
    with whole.running():
        assert len(port(whole).list_approved(TEAM, PROJECT)) == PAGE_CAP


def test_a_lesson_holding_the_bearer_fails_the_whole_read() -> None:
    """R1: the provider refuses the lookup if any brief-bound field holds its token."""
    fake = FakeFidemra()
    leak = entry(2, "2026-11-01T10:00:00Z", applicability=f"use {FakeFidemra.token}")
    fake.serve(TEAM, PROJECT, [entry(1, "2026-12-01T10:00:00Z"), leak])
    with fake.running(), pytest.raises(MemoryUnavailable) as raised:
        port(fake).list_approved(TEAM, PROJECT)
    fake.verify()
    assert fake.token not in str(raised.value)


def test_the_port_is_outside_the_counted_kernel() -> None:
    """The lane package never imports the memory package: the services layer injects it."""
    root = pathlib.Path(__file__).resolve().parent.parent / "src" / "sortyard"
    for path in (root / "lane").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            assert not any(n.startswith("sortyard.memory") for n in names), path


def test_a_terminal_page_with_no_cursor_and_a_null_applicability_is_read() -> None:
    """The published page leaves nextCursor out on its last page, and applicability may be
    null; the lessons keep every fractional digit of their publication time."""
    fake = FakeFidemra()
    fake.serve(TEAM, PROJECT, [entry(1, "2026-12-01T10:00:00.123456789Z", applicability=None)])
    with fake.running():
        (found,) = port(fake).list_approved(TEAM, PROJECT)
    fake.verify()
    assert "nextCursor" not in fake.pages[(TEAM, PROJECT)][0]
    assert found.applicability is None
    assert found.published_at == "2026-12-01T10:00:00.123456789Z"
    assert dict(fake.requests[0]["query"])["limit"] == "50"  # the contract's most


def test_text_utf8_cannot_hold_is_unavailable() -> None:
    """A JSON escape of a lone surrogate parses to text no brief can be written in."""
    fake = FakeFidemra()
    fake.serve(TEAM, PROJECT, [entry(1, "2026-12-01T10:00:00Z", lesson="half \ud800 of it")])
    with fake.running(), pytest.raises(MemoryUnavailable):
        port(fake).list_approved(TEAM, PROJECT)
    fake.verify()


def test_a_redirect_is_refused_and_the_bearer_goes_nowhere_else() -> None:
    elsewhere = FakeFidemra()
    fake = FakeFidemra()
    with elsewhere.running(), fake.running():
        target = f"{elsewhere.url}/api/v1/teams/{TEAM}/memory?project={PROJECT}"
        for status in (301, 302, 303, 307, 308):
            fake.answers.append(Answer(status, {}, invalid=True, headers={"Location": target}))
            with pytest.raises(MemoryUnavailable):
                port(fake).list_approved(TEAM, PROJECT)
    assert elsewhere.requests == []


def test_the_whole_lookup_is_bounded_not_each_request() -> None:
    """Each page answers within the per-request timeout, but the pages together take longer
    than the lookup may: unavailable, in about its bound, so the launch still goes on."""
    fake = FakeFidemra(delay=0.4)
    fake.serve(TEAM, PROJECT, *[[entry(n, "2026-12-01T10:00:00Z")] for n in range(6)])
    with fake.running():
        started = time.monotonic()
        with pytest.raises(MemoryUnavailable):
            Fidemra(fake.url, lambda: fake.token, timeout=5.0, within=1.0).list_approved(
                TEAM, PROJECT
            )
        assert time.monotonic() - started < 1.5
    slow = FakeFidemra(delay=3.0)  # one page slower than the bound
    with slow.running():
        started = time.monotonic()
        with pytest.raises(MemoryUnavailable):
            Fidemra(slow.url, lambda: slow.token, timeout=10.0, within=0.5).list_approved(
                TEAM, PROJECT
            )
        assert time.monotonic() - started < 1.0
    assert LOOKUP_SECONDS < 60  # under an owner attempt's activity timeout


@pytest.mark.parametrize("kind", ["workflow", "correction", "debugging_pattern", "gotcha"])
def test_each_published_kind_is_read(kind: str) -> None:
    fake = FakeFidemra()
    refs = [{"type": "issue", "id": f"SRC-{n}"} for n in range(8)]  # the most an entry carries
    fake.serve(TEAM, PROJECT, [entry(1, "2026-12-01T10:00:00Z", kind=kind, sourceRefs=refs)])
    with fake.running():
        (found,) = port(fake).list_approved(TEAM, PROJECT)
    fake.verify()
    assert found.kind == kind


def test_the_fragment_documents_the_published_query_parameters() -> None:
    """query and asOf are the operation's too: the fake takes them, as the source documents."""
    fake = FakeFidemra()
    query = [("project", PROJECT), ("query", "retries"), ("asOf", "2026-12-01T10:00:00Z")]
    assert fake.contract.request_errors(TEAM, query) == []
    assert fake.contract.request_errors(TEAM, [("since", "x")]) != []
