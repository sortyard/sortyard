"""Acceptance (component 11, sy-concierge-routine-stops; design of record
docs/decisions/concierge-routine-stops.md, build step 1): the known-flake signature registry.

- CASE 1: checkDefinition of a flake-signatures text answers no errors for a valid signature,
  and names each broken rule (a pattern that does not compile, an empty test, a missing
  evidence, a repeated test and pattern) by its signature's index.
- CASE 2: adoptDefinitionVersion stores version 1 with its audit entry and ledger Event naming
  the actor, and getEffectiveDefinition answers it; a project's own version is its alone.
- CASE 3: a workspace that adopted none is answered the image default, with no signatures.
- CASE 5: `flakes.match` needs both the test id and the pattern found in the output.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from sortyard import definitions as d
from sortyard import flakes
from sortyard.api import handlers
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.pg import requires_postgres
from tests.worker_harness import LANE

BASE = f"/definitions/{d.FLAKE_SIGNATURES}"
TEST = "tests/test_api.py::test_reconnects"
PATTERN = r"ConnectionResetError: \[Errno 104\]"
EVIDENCE = "Fails about one run in forty on the shared runner; passes on rerun (SORTYARD-302)."


def signature(test: str = TEST, pattern: str = PATTERN, evidence: str = EVIDENCE) -> str:
    return f"[[signature]]\ntest = {test!r}\npattern = '''{pattern}'''\nevidence = {evidence!r}\n"


VALID = signature()
OPERATOR = {"kind": "operator", "id": "op-operator"}


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


# CASE 1 -------------------------------------------------------------------------------------


def test_one_valid_signature_checks_clean_and_its_record_holds_it() -> None:
    errors, record = d.check(d.FLAKE_SIGNATURES, VALID)
    assert errors == []
    assert record == {"signatures": [{"test": TEST, "pattern": PATTERN, "evidence": EVIDENCE}]}


def test_each_broken_rule_is_named_by_signature_index() -> None:
    text = "\n".join(
        [
            signature(),  # 1: valid
            signature(pattern="(unclosed"),  # 2: does not compile
            signature(test=""),  # 3: empty test
            "[[signature]]\ntest = 'a'\npattern = 'b'\n",  # 4: no evidence
            signature(),  # 5: the same test and pattern as 1
        ]
    )
    errors, record = d.check(d.FLAKE_SIGNATURES, text)
    assert record is None
    assert len(errors) == 4, errors
    assert errors[0].startswith("signature 2: pattern does not compile")
    assert errors[1].startswith("signature 3: test")
    assert errors[2].startswith("signature 4: evidence is missing")
    assert errors[3] == "signature 5: the same test and pattern as signature 1"


def test_limits_are_refused_and_patterns_are_compiled_never_run() -> None:
    long_pattern = signature(pattern="x" * (d.PATTERN_LIMIT + 1))
    long_evidence = signature(evidence="y" * (d.EVIDENCE_LIMIT + 1))
    assert d.check(d.FLAKE_SIGNATURES, signature(pattern="x" * d.PATTERN_LIMIT))[0] == []
    assert "longer than 512" in d.check(d.FLAKE_SIGNATURES, long_pattern)[0][0]
    assert "longer than 2000" in d.check(d.FLAKE_SIGNATURES, long_evidence)[0][0]
    # A pattern with an empty alternative is checked by compiling it, not by running it: the
    # matcher, not the check, keeps it from matching on the test id alone.
    assert d.check(d.FLAKE_SIGNATURES, signature(pattern="^$|ConnectionResetError"))[0] == []
    # A pattern that would take exponential time on its input is compiled and never run.
    assert d.check(d.FLAKE_SIGNATURES, signature(pattern="(a*)*b|^(x+x+)+y$"))[0] == []
    # Evidence that prints the text \u0000 holds no NUL character and is adopted; an escape
    # that decodes to one is refused.
    head = f"[[signature]]\ntest = '{TEST}'\npattern = 'Timeout'\n"
    printed = head + "evidence = 'saw \\u0000 in it'\n"
    assert d.check(d.FLAKE_SIGNATURES, printed)[0] == []
    decoded = head + 'evidence = "a\\u0000b"\n'
    assert "NUL" in d.check(d.FLAKE_SIGNATURES, decoded)[0][0]
    assert d.check(d.FLAKE_SIGNATURES, "[[signature]]\ntest = 'a'\n")[0][0].startswith(
        "signature 1: pattern"
    )
    assert d.check(d.FLAKE_SIGNATURES, "rule = 1\n")[0] == [
        "unknown key 'rule': a text holds [[signature]] entries"
    ]


@requires_postgres
def test_check_definition_through_the_api(api: Api) -> None:
    ok = api.ws("POST", f"{BASE}/check", "operator", {"text": VALID})
    assert ok.status == 200, ok.body
    assert ok.body == {"ok": True, "errors": []}
    broken = (
        signature() + signature(pattern="(") + signature(pattern="x", evidence="") + signature()
    )
    bad = api.ws("POST", f"{BASE}/check", "operator", {"text": broken})
    assert bad.status == 200 and bad.body["ok"] is False
    assert [e.split(":")[0] for e in bad.body["errors"]] == [
        "signature 2",
        "signature 3",
        "signature 4",
    ]


# CASE 2 -------------------------------------------------------------------------------------


@requires_postgres
def test_an_adoption_is_version_1_audited_and_effective_for_the_workspace(api: Api) -> None:
    adopted = api.ws("POST", f"{BASE}/versions", "operator", {"text": VALID})
    assert adopted.status == 201, adopted.body
    assert adopted.body["version"] == 1 and adopted.body["kind"] == d.FLAKE_SIGNATURES
    assert adopted.body["adopted_by"] == OPERATOR
    effective = api.ws("GET", BASE, "viewer")
    assert effective.status == 200, effective.body
    assert effective.body["scope"] == "workspace" and effective.body["version"] == 1
    assert effective.body["text"] == VALID
    for project in ("proj-a", "proj-b"):
        scoped = api.ws("GET", f"{BASE}?project_id={project}", "viewer").body
        assert scoped["scope"] == "workspace" and scoped["version"] == 1
    listed = api.ws("GET", f"{BASE}/versions", "viewer").body["items"]
    assert [v["version"] for v in listed] == [1]
    ident = f"{d.FLAKE_SIGNATURES}/workspace/{WS}"
    with api.db() as conn:
        for table in ("audit_log", "event"):
            rows = conn.execute(
                f"SELECT doc FROM sortyard.{table} WHERE doc -> 'object' ->> 'id' = %s", (ident,)
            ).fetchall()
            assert len(rows) == 1, table
            assert "op-operator" in str(rows[0][0]), table


@requires_postgres
def test_a_projects_own_version_is_answered_for_that_project_only(api: Api) -> None:
    asked = {"text": VALID, "project_id": "proj-a"}
    adopted = api.ws("POST", f"{BASE}/versions", "operator", asked)
    assert adopted.status == 201, adopted.body
    assert adopted.body["scope"] == "project" and adopted.body["version"] == 1
    a = api.ws("GET", f"{BASE}?project_id=proj-a", "viewer").body
    assert a["scope"] == "project" and a["project_id"] == "proj-a" and a["text"] == VALID
    b = api.ws("GET", f"{BASE}?project_id=proj-b", "viewer").body
    assert b["scope"] == "default" and b["text"] == d.image_text(d.FLAKE_SIGNATURES)
    assert api.ws("GET", BASE, "viewer").body["scope"] == "default"


@requires_postgres
def test_a_broken_text_is_refused_and_nothing_is_stored(api: Api) -> None:
    refused = api.ws("POST", f"{BASE}/versions", "operator", {"text": signature(test="")})
    assert refused.status == 422, refused.body
    assert refused.body["errors"][0].startswith("signature 1: test")
    assert api.ws("GET", f"{BASE}/versions", "viewer").body["items"] == []


# CASE 3 -------------------------------------------------------------------------------------


def test_the_image_default_has_no_signatures_and_checks_clean() -> None:
    default = d.default(d.FLAKE_SIGNATURES)
    assert default.scope == "default" and default.version is None
    assert default.record == {"signatures": []}
    assert d.check(d.FLAKE_SIGNATURES, default.text) == ([], {"signatures": []})


@requires_postgres
def test_a_workspace_that_adopted_none_is_answered_the_image_default(api: Api) -> None:
    effective = api.ws("GET", BASE, "viewer")
    assert effective.status == 200, effective.body
    assert effective.body["scope"] == "default" and effective.body["version"] is None
    assert effective.body["text"] == d.image_text(d.FLAKE_SIGNATURES)
    assert d.check(d.FLAKE_SIGNATURES, effective.body["text"]) == ([], {"signatures": []})
    shipped = api.ws("GET", f"{BASE}/default", "viewer")
    assert shipped.status == 200 and shipped.body["text"] == effective.body["text"]


# CASE 5 -------------------------------------------------------------------------------------

OUTPUT = "....F\nE   ConnectionResetError: [Errno 104] Connection reset by peer\n1 failed\n"


def record(*texts: str) -> dict[str, Any]:
    errors, checked = d.check(d.FLAKE_SIGNATURES, "\n".join(texts))
    assert errors == [] and checked is not None
    return checked


def test_match_needs_the_test_and_the_pattern_in_the_output() -> None:
    other = signature(test="tests/test_other.py::test_x", pattern="Timeout")
    held = record(other, VALID)
    found = flakes.match(held, TEST, OUTPUT)
    assert found == {"test": TEST, "pattern": PATTERN, "evidence": EVIDENCE}
    # The same output under another test id matches nothing.
    assert flakes.match(held, "tests/test_api.py::test_other", OUTPUT) is None
    # The same test with output the pattern does not find matches nothing.
    assert flakes.match(held, TEST, "AssertionError: 1 != 2\n") is None
    assert flakes.match(held, TEST, "") is None
    # No signatures: nothing.
    assert flakes.match(d.default(d.FLAKE_SIGNATURES).record, TEST, OUTPUT) is None


def test_match_answers_the_first_signature_that_matches() -> None:
    first = signature(pattern="Errno 104", evidence="first")
    second = signature(pattern="Connection reset", evidence="second")
    assert flakes.match(record(first, second), TEST, OUTPUT)["evidence"] == "first"  # type: ignore[index]
    assert flakes.match(record(second, first), TEST, OUTPUT)["evidence"] == "second"  # type: ignore[index]


def test_match_never_matches_on_a_test_id_alone() -> None:
    held = {"signatures": [{"test": TEST, "pattern": "", "evidence": "x"}]}
    assert flakes.match(held, TEST, OUTPUT) is None
    held = {"signatures": [{"test": TEST, "pattern": ".*", "evidence": "x"}]}
    assert flakes.match(held, TEST, "") is None
    held = {"signatures": [{"test": TEST, "pattern": "a*", "evidence": "x"}]}
    assert flakes.match(held, TEST, "Timeout\n") is None
    # An empty alternative never matches alone; the pattern's real alternative still does.
    either = signature(pattern="^$|ConnectionResetError")
    assert flakes.match(record(either), TEST, OUTPUT) is not None
    assert flakes.match(record(either), TEST, "") is None
    assert flakes.match(record(either), TEST, "AssertionError: 1 != 2\n") is None
