"""Acceptance (audit of 2026-12-07, S1): every read of an item serves its stored records through
one redaction (`sortyard.api.handlers.redacted`), so no read serves a secret another withholds.

The fixtures are the probe secrets the audit planted: a classic GitHub token (`ghp_`), a
fine-grained one (`github_pat_`), an AWS access key id, and a `DB_PASSWORD=` assignment. Each is
put wherever an item's records can hold text a check printed, a worker wrote or a reviewer
reported: a red stay's output, a stuck fixer's reason, a review's findings, a build's proof,
a fix's answer reasons, GitHub's refusal, a decision's question (the timeline's Event carries
it), and plain fields of a detail. getItem, getItemTimeline, listItemRuns and getItemFindings
are then read through the real API, and no reply holds any of them.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest

from sortyard import redaction
from sortyard.api import handlers
from sortyard.kernel.ledger import Ledger
from sortyard.lane.jobs import BRIEF_KEY
from sortyard.lane.worker import job_name
from tests.api_harness import ITEM, WS, Api, running_api
from tests.fake_jobs import FakeCluster
from tests.pg import requires_postgres
from tests.test_job_log import STAY, collector, launched
from tests.test_lane_github import call as github_call
from tests.test_lane_github import red_world
from tests.test_lane_github import world as github_world
from tests.test_lane_worker import TENANT, call, world
from tests.verify_table import verify_table

GHP = "ghp_" + "Z" * 36
PAT = "github_pat_" + "11ABCDEFG0" * 4 + "_" + "x9Y8z7W6v5" * 5
AWS = "AKIAIOSFODNN7EXAMPLE"
DB_SECRET = "hunter2-probe-db-pass"
DB = f"DB_PASSWORD={DB_SECRET}"
QUOTED_SECRET = "quoted probe pass"  # a quoted value with spaces: masked whole
QUOTED = f'DB_PASSWORD="{QUOTED_SECRET}"'
# Text a check printed that no credential pattern recognises: withheld as printed text.
OPAQUE = "opaque-7f3c1e9a-printed-by-a-check"
BASE_CHECK = "base-check-zqx"  # a check name GitHub reported, not configured: withheld
SECRETS = (GHP, PAT, AWS, DB_SECRET, QUOTED_SECRET, OPAQUE, BASE_CHECK)
SAID = f"export GITHUB_TOKEN={GHP}\nGH_PAT {PAT}\naws {AWS}\n{DB}\n{QUOTED}\n{OPAQUE}\n"
H, B = "a" * 40, "b" * 40

FINDINGS = [
    {"key": f"leak-{GHP}", "text": f"the log prints {SAID}", "kind": "security"},
    {"key": "naming", "text": f"rename; see {AWS}", "repository": "x/y", "file": f"{PAT}.py"},
]
# The stays of one item, in order: each state and the detail it entered with.
STAYS: list[tuple[str, dict[str, Any]]] = [
    ("building", {"head": None, "note": f"started with {DB}", f"key-{GHP}": 1}),
    ("checking", {"head": H, "proof": [{"what": f"ran {GHP}", "command": f"make {QUOTED}"}]}),
    (
        "waiting",
        {"need": "base-green", "base_head": B, "base_failed": [BASE_CHECK], "output": OPAQUE},
    ),
    ("reviewing", {"head": H, "finding": "checks failed: test", "output": SAID, "failed": [AWS]}),
    ("fixing", {"head": H, "finding": FINDINGS[0]["key"], "findings": FINDINGS, "dropped": 0}),
    (
        "escalated",
        {
            "head": B,
            "answers": {"codes": "d,-", "reasons": {"0": SAID}},
            "unresolved": [1],
            "reason": f"stuck: {SAID}",
            "refusals": {"said": SAID},
            "summary": f"{AWS} {GHP}",
            "question": {
                "state": "fixing",
                "cause": "outcome",
                "outcome": "unresolved",
                "detail": {"head": B, "output": SAID, "unresolved": [1], "note": PAT},
            },
        },
    ),
]


def record(ledger: Ledger, item: str) -> None:
    """The item and its stays, as its workflow records them (each stay a transition)."""
    ledger.create_item(tenant=WS, item=item, project="proj-a", title=item)
    table = verify_table()
    at = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    before: str | None = None
    for n, (state, detail) in enumerate(STAYS, 1):
        declared = table.state(state)
        question = detail.get("question")
        transition = {
            "item": item,
            "tenant": WS,
            "sequence": n,
            "state": state,
            "state_kind": declared.kind,
            "lifecycle": declared.lifecycle,
            "owner": declared.owner,
            "limit": declared.limit.text if declared.limit else None,
            "reason": declared.reason,
            "entered_at": (at + timedelta(minutes=n)).isoformat(),
            "from_state": before,
            "from_kind": None,
            "cause": "start" if before is None else "outcome",
            "outcome": None if before is None else "findings",
            "decision": {"answer": "escalate", "question": question} if question else None,
            "detail": detail,
        }
        ledger.record(transition)
        if declared.owner == "person":  # asked by an Event, as the lane runtime asks
            ledger.escalate(transition, {**detail, "person_must_answer": True})
        before = state


def leaked(reply: Any) -> list[str]:
    said = json.dumps(reply, default=str)
    return [secret for secret in SECRETS if secret in said]


@pytest.fixture
def api() -> Iterator[Api]:
    yield from running_api()


def test_the_fixtures_are_credential_shaped_and_one_function_withholds_them() -> None:
    for _, detail in STAYS:
        assert leaked(detail)  # every stay holds at least one probe secret
        assert not leaked(handlers.redacted(detail)), detail


@requires_postgres
def test_no_read_of_an_item_serves_a_probe_secret(api: Api) -> None:
    record(Ledger(functools.partial(psycopg.connect, api.conninfo)), "PROBE-1")
    reads = {
        "getItem": "/items/PROBE-1",
        "getItemTimeline": "/items/PROBE-1/timeline",
        "listItemRuns": "/items/PROBE-1/runs",
        "getItemFindings": "/items/PROBE-1/findings",
    }
    for operation, path in reads.items():
        reply = api.ws("GET", path, "viewer")
        assert reply.status == 200, (operation, reply.body)
        assert not leaked(reply.body), (operation, reply.body)
    # What is served still reads: the runs in order with their heads, the timeline with every
    # stay, the open question, and the review's findings by place and blocking kind.
    runs = api.ws("GET", reads["listItemRuns"], "viewer").body["items"]
    assert [r["state"] for r in runs] == [state for state, _ in STAYS]
    reviewing = runs[[r["state"] for r in runs].index("reviewing")]["detail"]
    assert reviewing["head"] == H and "output" not in reviewing
    # The escalation Event carries the escalated stay's detail as its facts: redacted as the
    # stay is, its typed facts kept.
    (asked,) = [
        e
        for e in api.ws("GET", reads["getItemTimeline"], "viewer").body["items"]
        if e["transition"]["name"] == "escalation"
    ]
    assert asked["facts"]["person_must_answer"] is True and asked["facts"]["unresolved"] == [1]
    assert "reason" not in asked["facts"] and "output" not in asked["facts"]["question"]["detail"]
    timeline = api.ws("GET", reads["getItemTimeline"], "viewer").body["items"]
    assert len(timeline) >= len(STAYS)
    item = api.ws("GET", reads["getItem"], "viewer").body
    assert item["state"] == "escalated" and item["detail"]["unresolved"] == [1]
    assert item["detail"]["answers"] == {"codes": "d,-"}
    found = api.ws("GET", reads["getItemFindings"], "viewer").body
    (review,) = [r for r in found["rounds"] if r["kind"] == "review"]
    assert review["findings"] == [{"index": 0, "kind": "security"}, {"index": 1, "kind": None}]


def test_a_persons_inputs_on_the_timeline_are_kept_whole_and_masked() -> None:
    """An amendment's or an answer's input Event (a spec, a scope, links, previous and new) is
    a person's words, not workflow evidence: kept as given, `detail` keys and all, with
    credential-shaped text masked."""
    spec = {"outcome": "o", "detail": {"reason": "why the spec says so"}, "note": GHP}
    for name in ("amend", "answer"):
        entry = {"transition": {"name": name}, "facts": {"previous": {"spec": spec}}}
        served = handlers._served(entry)
        shown = served["facts"]["previous"]["spec"]
        assert shown["detail"] == {"reason": "why the spec says so"} and not leaked(served)


def test_a_quoted_or_keyed_credential_is_masked_whole() -> None:
    masked = handlers._masked({f"k-{GHP}": f"run {QUOTED} then", "x": "TOKEN='a b c'"})
    assert not leaked(masked) and "a b c" not in json.dumps(masked)


@requires_postgres
def test_no_log_or_brief_holds_a_credential_after_an_escaped_newline(api: Api) -> None:
    """A Job prints text in which a newline is a backslash and an `n`: a line of JSON, a finding
    that quotes one (JSON in JSON) and a check's output that was cut and no longer parses. The
    item's log, read through the API, and the brief its fix is given, with that output as the
    failed check's and as an earlier round's, hold none of the credentials that begin a line
    there, two `Bearer` lines in a row included, and every ordinary word. Nor does either hold a
    part of a password with a backslash of its own, a field of JSON in JSON, or a token the check
    reader's own cut (the real one, of a job's log and its lines) falls in."""
    jwt = ".".join(["eyJ" + "a" * 12, "b" * 12, "c" * 12])
    said = (
        f"ran:\n{GHP}\n{PAT}\n{AWS}\n{jwt}\nBearer first-{OPAQUE}\nBearer {OPAQUE}\n{DB}\n"
        f"API_KEY=\n{DB_SECRET}\nPASSWORD=\nBearer {OPAQUE}\nBearer\t{OPAQUE}\n"
        f"PASSWORD=ab\\new-{OPAQUE}\nnext\ttask\nend"
    )
    line = json.dumps({"log": said})
    cut = str({"checks": [{"log": said}]})[:-4]
    fields = json.dumps({"log": json.dumps({"password": f'a "b" {OPAQUE}', "user": "bob"})})
    words = json.dumps("the token\nsecretary\tbearers\nrisk-assessment-of-the-new-release\rsystem")
    with FakeCluster() as cluster:
        job = launched(cluster)
        printed = [
            line,
            json.dumps({"finding": line}),
            cut,
            fields,
            f"PASSWORD=ab\\new-{OPAQUE}",
            words,
        ]
        cluster.write(job, "agent", "".join(f"{text}\n" for text in printed))
        assert collector(api, cluster, [STAY]).run_pass() == len(printed)
    read = api.ws("GET", f"/items/{ITEM}/log?dispatch=1", "viewer")
    assert read.status == 200, read.body
    shown = [entry["text"] for entry in read.body["lines"]]
    assert not leaked(shown) and jwt not in str(shown), shown
    assert json.loads(shown[0])["log"].endswith(
        "\nBearer ***\nBearer ***\nDB_PASSWORD=***\nAPI_KEY=\n***\nPASSWORD=\nBearer ***"
        "\nBearer\t***\nPASSWORD=***\nnext\ttask\nend"
    )
    assert '\\"user\\": \\"bob\\"' in shown[3]
    # Ordinary words, after an escape too, stay.
    assert shown[-2:] == ["PASSWORD=***", words]

    # What the reader keeps of this log begins inside its token, and a line of it is cut in one.
    printed_log = (
        f"{'x ' * 9000}{GHP} {'y ' * 1287}z\n=== short test summary info ===\n"
        f"FAILED a.py::t - {'w ' * 135}{GHP}\n=== 1 failed in 1s ===\n"
    )
    with github_world() as g:
        ci, _ = red_world(g, ["test"], log=printed_log.encode())
        read_red = ci(github_call("checking"))
    assert read_red is not None
    (entry,) = read_red["detail"]["output"]["checks"]
    assert entry["log"].startswith("[cut] ") and entry["failure"]["failed_tests"]
    assert "ZZ" not in json.dumps(read_red["detail"])

    red = {"finding": "checks failed: test", "output": cut}
    rounds = [{"state": "building", "outcome": "built", "head": H, **red}]
    with world() as w:
        w.mask = redaction.masked  # as the service hands it in (services/kernel.py)
        w.launcher().launch(call("ITEM-1", "fixing", 2, detail=red, history=rounds))
        held = w.cluster.get("configmap", job_name(TENANT, "ITEM-1", 2))["data"][BRIEF_KEY]
    given = json.loads(held)
    assert not leaked(held) and jwt not in held, held
    for output in (given["finding"]["output"], given["history"][0]["output"]):
        assert output == shown[2] and json.dumps(output)[1:-1] in given["text"]


@requires_postgres
def test_get_item_masks_a_credential_in_the_items_spec() -> None:
    """A spec a person gave with a credential in it: getItem masks it, as the timeline does."""
    from tests.api_harness import FakeStarts
    from tests.kernel_db import SPEC
    from tests.worker_harness import LANE

    kernel = handlers.Kernel({LANE.name: LANE}, FakeStarts())
    for api in running_api(kernel=kernel):
        spec = {**SPEC, "outcome": f"rotate {GHP} and {AWS}"}
        asked = {
            "id": "SPEC-1",
            "project_id": "proj-a",
            "title": "t",
            "lane": LANE.name,
            "repository": "walwarden/app",
            "spec": spec,
        }
        assert api.ws("POST", "/items", "operator", asked).status == 201
        reply = api.ws("GET", "/items/SPEC-1", "viewer")
        assert reply.status == 200 and not leaked(reply.body), reply.body


def test_a_workers_token_count_is_kept_and_every_token_is_masked() -> None:
    """Lead direction 2026-12-08 9:50 PM ET: the worker's stats (`input_tokens`,
    `peak_context_tokens`, ...) were masked in the kept log. Only those names, exactly, as a
    quoted JSON key with a whole decimal number ending at a JSON delimiter, are kept; every other
    value, name or shape holding `token` is masked as before (review of #299: numeric
    credentials under plural names, value boundaries, closing braces, negative numbers)."""
    for kept in (
        '{"stats":{"input_tokens":12345,"peak_context_tokens":88538,"turns":3}}',
        '{"stats":{"input_tokens":12345}}',  # the closing braces stay, the JSON stays valid
        '{"cache_read_tokens": 7, "cache_write_tokens":0, "output_tokens":9}',
    ):
        assert redaction.masked(kept) == kept
        json.loads(kept)
    for secret in (
        "ACCESS_TOKENS=123456789",
        "X-Auth-Tokens: 123456789",
        '"access_tokens":123',
        '"ACCESS_TOKENS":123',
        "max_tokens=4096",
        "input_tokens=12,5",
        '"input_tokens":"123"',
        '"input_tokens":-1',
        '"input_tokens":123abc',
        '"xinput_tokens":5',
        "API_TOKEN=12345678",
        "token=987654321",
        "github_token: abcdef123456",
    ):
        assert "***" in redaction.masked(secret), secret
    assert redaction.masked("input_tokens=" + "ghp_" + "a" * 30) == "input_tokens=***"
    kept = redaction.masked(
        {
            "input_tokens": 5,
            "cache_read_tokens": 0,
            "access_tokens": 123,
            "peak_context_tokens": -1,
            "output_tokens": True,
            "input_tokens_x": 1,
            "api_token": "x",
        }
    )
    assert kept == {
        "input_tokens": 5,
        "cache_read_tokens": 0,
        "access_tokens": "***",
        "peak_context_tokens": "***",
        "output_tokens": "***",
        "input_tokens_x": "***",
        "api_token": "***",
    }
