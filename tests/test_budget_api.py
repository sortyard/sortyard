"""Acceptance (sy-budget-api-v2, SY-DEC-029 (5).1, (5).6 and build entry 3; SORTYARD-308): budgets
as records through the API, with each budget's spent this calendar month.

CASE 1-6 run over HTTP against the API service and a real Postgres (tests/api_harness.py). The
stays are seeded through the ledger's record step (`tests.kernel_db.enter`, `Ledger.record`),
their detail holding `usage` in the record shape of SY-DEC-029 (1). Each test uses projects and
items of its own, so the spent of one test's budgets counts only its own stays.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from sortyard.api import auth
from sortyard.kernel.ledger import Ledger
from tests.api_harness import WS, Api, project, role_binding, running_api
from tests.kernel_db import enter
from tests.pg import requires_postgres

ADMIN = {"kind": "operator", "id": "op-admin"}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    for handle in running_api():
        for pid in ("bud-1", "bud-2", "bud-3", "bud-4"):
            handle.insert("project", project(pid))
        handle.insert(
            "operator",
            {
                "id": "op-a-admin",
                "workspace_id": WS,
                "subject": "oidc|a-admin",
                "display_name": "a-admin",
                "state": "active",
            },
        )
        rb = role_binding("rb-a-admin", "operator", "op-a-admin", "admin")
        rb["scope"] = {"kind": "project", "ref": "proj-a"}
        handle.insert("role_binding", rb)
        with handle.db() as conn:
            handle.tokens["a-admin"] = auth.issue_operator_token(
                conn, rb["id"], on_behalf_of="test-operator"
            ).token
        yield handle


def usage(
    amount: float | None, *, currency: str = "USD", inp: int = 0, out: int = 0, **more: Any
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "provider": "anthropic",
        "model": "opus",
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_tokens": 999_999,
        "cache_write_tokens": 888_888,
        "wall_seconds": 60,
        "cost": {"amount": 12345.0, "currency": currency, "basis": "reported"},
        "list_equivalent": None if amount is None else {"amount": amount, "currency": currency},
        "source": "reported",
        "price_version": "2026-12",
    }
    doc.update(more)
    return doc


def stay(api: Api, item: str, project_id: str, use: dict[str, Any], **fields: Any) -> None:
    """One item of `project_id` with one building stay whose detail holds `use`, recorded
    through the ledger's record step."""
    ledger = Ledger(api.db)
    ledger.create_item(tenant=WS, item=item, project=project_id, title=item)
    enter(api.db, item, "admitted")
    enter(api.db, item, "building", detail={"usage": use}, **fields)


def put(api: Api, bid: str, body: dict[str, Any], role: str = "admin") -> Any:
    return api.ws("PUT", f"/budgets/{bid}", role, body)


def listed(api: Api, role: str = "viewer") -> dict[str, dict[str, Any]]:
    r = api.ws("GET", "/budgets", role)
    assert r.status == 200, r.body
    return {b["id"]: b for b in r.body["items"]}


def stored(api: Api, bid: str) -> int:
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.budget WHERE workspace_id = %s AND id = %s", [WS, bid]
        ).fetchone()
    assert row is not None
    return int(row[0])


def audits(api: Api, bid: str) -> list[dict[str, Any]]:
    with api.db() as conn:
        rows = conn.execute(
            "SELECT doc FROM sortyard.audit_log WHERE workspace_id = %s"
            " AND doc -> 'object' ->> 'kind' = 'budget' AND doc -> 'object' ->> 'id' = %s"
            " ORDER BY doc ->> 'ts'",
            [WS, bid],
        ).fetchall()
    return [r[0] for r in rows]


def events(api: Api, bid: str) -> int:
    with api.db() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sortyard.event WHERE object_kind = 'budget' AND object_id = %s",
            [bid],
        ).fetchone()
    assert row is not None
    return int(row[0])


def next_month(now: datetime) -> str:
    if now.month == 12:
        return f"{now.year + 1}-01-01T00:00:00Z"
    return f"{now.year}-{now.month + 1:02d}-01T00:00:00Z"


@requires_postgres
def test_case_1_an_admin_puts_a_money_and_a_token_budget(api: Api) -> None:
    money = put(
        api,
        "ws-money",
        {"scope": "workspace", "period": "month", "limit": {"amount": 100, "currency": "USD"}},
    )
    assert money.status == 201, money.body
    tokens = put(
        api,
        "proj-tokens",
        {"scope": "project", "scope_id": "proj-b", "limit": {"tokens": 2_000_000}},
    )
    assert tokens.status == 201, tokens.body
    got = listed(api)
    assert got["ws-money"]["limit"] == {"amount": 100, "currency": "USD"}
    assert (got["ws-money"]["scope"], got["ws-money"]["scope_id"]) == ("workspace", WS)
    assert got["proj-tokens"]["limit"] == {"tokens": 2_000_000}
    assert (got["proj-tokens"]["scope"], got["proj-tokens"]["scope_id"]) == ("project", "proj-b")
    for bid in ("ws-money", "proj-tokens"):
        assert got[bid]["limit_revision"] == 1 and got[bid]["updated_by"] == ADMIN
        assert got[bid]["period"] == "month"
        written = audits(api, bid)
        assert len(written) == 1 and written[0]["action"] == "create"
        assert events(api, bid) == 1
    for bid in ("ws-money", "proj-tokens"):
        assert api.ws("DELETE", f"/budgets/{bid}", "admin").status == 204


@requires_postgres
def test_case_2_spent_is_this_months_list_equivalent_or_tokens(api: Api) -> None:
    now = datetime.now(UTC)
    stay(api, "c2-a", "bud-1", usage(1.25, inp=1000, out=500))
    stay(api, "c2-b", "bud-1", usage(2.5, inp=10, out=20))
    # Another currency, an unpriced stay and another project charge the money budget nothing.
    stay(api, "c2-c", "bud-1", usage(7.0, currency="EUR", inp=1, out=2))
    stay(api, "c2-d", "bud-1", usage(None, inp=3, out=4))
    stay(api, "c2-e", "bud-2", usage(50.0, inp=100_000, out=100_000))
    # Last month's stay is not this period's.
    earlier = (now.replace(day=1) - timedelta(days=3)).isoformat()
    stay(api, "c2-f", "bud-1", usage(40.0, inp=70_000, out=70_000), entered_at=earlier)
    assert (
        put(
            api,
            "c2-money",
            {"scope": "project", "scope_id": "bud-1", "limit": {"amount": 10, "currency": "USD"}},
        ).status
        == 201
    )
    assert (
        put(
            api, "c2-tokens", {"scope": "project", "scope_id": "bud-1", "limit": {"tokens": 1000}}
        ).status
        == 201
    )
    got = listed(api)
    money, tokens = got["c2-money"], got["c2-tokens"]
    # The reported cost (12345 a stay) is not what is charged.
    assert money["spent"] == {"amount": 3.75, "currency": "USD"}
    assert money["remaining"] == {"amount": 6.25, "currency": "USD"}
    assert money["spent_state"] is False
    # input + output only: cache tokens are not counted.
    assert tokens["spent"] == {"tokens": 1000 + 500 + 10 + 20 + 1 + 2 + 3 + 4}
    assert tokens["remaining"] == {"tokens": 0}  # never below zero
    assert tokens["spent_state"] is True
    assert money["resets_at"] == tokens["resets_at"] == next_month(now)


@requires_postgres
def test_case_3_spent_at_the_limit_exactly_and_one_cent_below(api: Api) -> None:
    stay(api, "c3-a", "bud-3", usage(4.99))
    stay(api, "c3-b", "bud-3", usage(5.01))
    assert (
        put(
            api,
            "c3-exact",
            {"scope": "project", "scope_id": "bud-3", "limit": {"amount": 10, "currency": "USD"}},
        ).status
        == 201
    )
    assert (
        put(
            api,
            "c3-above",
            {
                "scope": "project",
                "scope_id": "bud-3",
                "limit": {"amount": 10.01, "currency": "USD"},
            },
        ).status
        == 201
    )
    got = listed(api)
    assert got["c3-exact"]["spent_state"] is True
    assert got["c3-exact"]["remaining"] == {"amount": 0, "currency": "USD"}
    assert got["c3-above"]["spent_state"] is False
    assert got["c3-above"]["remaining"] == {"amount": 0.01, "currency": "USD"}


@requires_postgres
def test_case_4_limit_revision_and_delete(api: Api) -> None:
    body = {"scope": "project", "scope_id": "bud-4", "limit": {"tokens": 100}}
    assert put(api, "c4", body).status == 201
    same = put(api, "c4", body)
    assert same.status == 200 and same.body["limit_revision"] == 1
    changed = put(api, "c4", {**body, "limit": {"tokens": 200}})
    assert changed.status == 200 and changed.body["limit_revision"] == 2
    assert listed(api)["c4"]["limit"] == {"tokens": 200}
    assert len(audits(api, "c4")) == 3 and events(api, "c4") == 3
    gone = api.ws("DELETE", "/budgets/c4", "admin")
    assert gone.status == 204
    assert stored(api, "c4") == 0 and "c4" not in listed(api)
    written = audits(api, "c4")
    assert len(written) == 4 and written[-1]["action"] == "delete"
    assert events(api, "c4") == 4
    assert api.ws("DELETE", "/budgets/c4", "admin").status == 404


@requires_postgres
def test_case_5_operators_viewers_and_other_projects_admins_are_refused(api: Api) -> None:
    body = {"scope": "project", "scope_id": "proj-a", "limit": {"tokens": 100}}
    for role in ("operator", "viewer"):
        assert put(api, "c5", body, role).status == 403
    assert stored(api, "c5") == 0 and audits(api, "c5") == [] and events(api, "c5") == 0
    assert put(api, "c5", body).status == 201
    for role in ("operator", "viewer"):
        assert api.ws("DELETE", "/budgets/c5", role).status == 403
    assert stored(api, "c5") == 1 and events(api, "c5") == 1
    # A project-scoped admin writes its own project's budget, not another project's.
    other = {"scope": "project", "scope_id": "proj-b", "limit": {"tokens": 100}}
    assert put(api, "c5-other", other, "a-admin").status == 403
    assert (
        put(api, "c5-ws", {"scope": "workspace", "limit": {"tokens": 1}}, "a-admin").status == 403
    )
    assert stored(api, "c5-other") == 0 and events(api, "c5-other") == 0
    assert put(api, "c5-own", body, "a-admin").status == 201
    assert api.ws("DELETE", "/budgets/c5-own", "a-admin").status == 204


@requires_postgres
def test_case_6_refused_shapes_are_422(api: Api) -> None:
    acting = put(
        api, "c6", {"scope": "acting_identity", "scope_id": "ai-1", "limit": {"tokens": 100}}
    )
    assert acting.status == 422, acting.body
    assert "acting identities" in acting.body["detail"]
    for body in (
        {"scope": "workspace", "limit": {"amount": 1, "currency": "USD", "tokens": 100}},
        {"scope": "workspace", "limit": {"amount": 0, "currency": "USD"}},
        {"scope": "workspace", "limit": {"amount": -5, "currency": "USD"}},
        {"scope": "workspace", "limit": {"tokens": 0}},
        {"scope": "workspace", "limit": {"tokens": -1}},
        {"scope": "workspace", "period": "week", "limit": {"tokens": 100}},
        {"scope": "workspace", "period": "year", "limit": {"tokens": 100}},
    ):
        r = put(api, "c6", body)
        assert r.status == 422, (body, r.body)
    assert stored(api, "c6") == 0 and events(api, "c6") == 0


def raw_put(api: Api, bid: str, text: str, role: str = "admin") -> tuple[int, Any]:
    """A put whose body is sent as written, its answer read with numbers as Decimals: what a
    JSON number says, digit for digit, both ways."""
    req = urllib.request.Request(
        f"{api.base}/v1/workspaces/{WS}/budgets/{bid}", data=text.encode(), method="PUT"
    )
    req.add_header("Authorization", f"Bearer {api.tokens[role]}")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read(), parse_float=Decimal)
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read(), parse_float=Decimal)


def raw_list(api: Api) -> dict[str, Any]:
    req = urllib.request.Request(f"{api.base}/v1/workspaces/{WS}/budgets", method="GET")
    req.add_header("Authorization", f"Bearer {api.tokens['viewer']}")
    with urllib.request.urlopen(req, timeout=10) as resp:
        return {b["id"]: b for b in json.loads(resp.read(), parse_float=Decimal)["items"]}


@requires_postgres
def test_case_5_a_refusal_names_no_project_beyond_the_tokens_reach(api: Api) -> None:
    other = {"scope": "project", "scope_id": "bud-4", "limit": {"tokens": 100}}
    assert put(api, "c5-hidden", other).status == 201
    mine = {"scope": "project", "scope_id": "proj-a", "limit": {"tokens": 100}}
    for r in (
        put(api, "c5-hidden", mine, "a-admin"),
        api.ws("DELETE", "/budgets/c5-hidden", "a-admin"),
        put(api, "c5-new", other, "a-admin"),
    ):
        assert r.status == 403, r.body
        assert "bud-4" not in json.dumps(r.body)
    assert stored(api, "c5-hidden") == 1 and events(api, "c5-hidden") == 1


@requires_postgres
def test_case_4_a_money_limit_is_kept_exactly(api: Api) -> None:
    body = '{"scope": "project", "scope_id": "bud-4", "limit": {"amount": %s, "currency": "EUR"}}'
    status, doc = raw_put(api, "c4-exact", body % "1000000000000000.00")
    assert status == 201, doc
    status, doc = raw_put(api, "c4-exact", body % "1000000000000000.01")
    assert status == 200, doc
    assert doc["limit"]["amount"] == Decimal("1000000000000000.01")
    assert doc["limit_revision"] == 2
    assert raw_list(api)["c4-exact"]["limit"]["amount"] == Decimal("1000000000000000.01")
    assert raw_list(api)["c4-exact"]["remaining"]["amount"] == Decimal("1000000000000000.01")
    written = audits(api, "c4-exact")
    assert written[-1]["after"]["limit"]["amount"] == "1000000000000000.01"
    assert written[-1]["before"]["limit"]["amount"] == "1000000000000000"
    status, doc = raw_put(api, "c4-exact", body % "0.1234567890123456789")
    assert status == 422, doc


@requires_postgres
def test_case_6_limits_beyond_what_is_stored_are_422(api: Api) -> None:
    for limit in (
        {"tokens": 2**63},
        {"tokens": 10**30},
        {"amount": 10**18, "currency": "USD"},
        {"amount": 1e300, "currency": "USD"},
        {},
        {"currency": "USD"},
    ):
        r = put(api, "c6-big", {"scope": "workspace", "limit": limit})
        assert r.status == 422, (limit, r.body)
    assert stored(api, "c6-big") == 0 and events(api, "c6-big") == 0
    assert put(api, "c6-max", {"scope": "workspace", "limit": {"tokens": 2**63 - 1}}).status == 201
    assert listed(api)["c6-max"]["limit"] == {"tokens": 2**63 - 1}
    assert api.ws("DELETE", "/budgets/c6-max", "admin").status == 204


@requires_postgres
def test_case_2_remaining_keeps_the_supported_precision(api: Api) -> None:
    body = '{"scope": "workspace", "limit": {"amount": %s, "currency": "CHF"}}'
    widest = "999999999999999999.999999999999999999"
    status, doc = raw_put(api, "c2-widest", body % widest)
    assert status == 201, doc
    listed_budget = raw_list(api)["c2-widest"]
    assert listed_budget["limit"]["amount"] == Decimal(widest)
    assert listed_budget["spent"]["amount"] == 0
    assert listed_budget["remaining"]["amount"] == Decimal(widest)
    assert listed_budget["spent_state"] is False
    for refused in (
        "1000000000000000000",
        "9999999999999999999.5",
        "999999999999999999.9999999999999999999",
        "1e18",
    ):
        status, doc = raw_put(api, "c2-refused", body % refused)
        assert status == 422, (refused, doc)
    assert stored(api, "c2-refused") == 0 and events(api, "c2-refused") == 0
    assert api.ws("DELETE", "/budgets/c2-widest", "admin").status == 204


@requires_postgres
def test_case_2_remaining_is_the_exact_difference(api: Api) -> None:
    """Remaining is the limit less spent exactly, at the precision both need: a recorded spend
    finer than a limit's places is not rounded away."""
    stay(api, "c2-tiny", "bud-2", usage(9e-19, currency="XTS"))
    body = '{"scope": "project", "scope_id": "bud-2", "limit": {"amount": %s, "currency": "XTS"}}'
    status, doc = raw_put(api, "c2-tiny", body % "1e-18")
    assert status == 201, doc
    got = raw_list(api)["c2-tiny"]
    assert got["spent"]["amount"] == Decimal("9e-19")
    assert got["remaining"]["amount"] == Decimal("1e-19")
    assert got["spent_state"] is False
    stay(api, "c2-tiny-2", "bud-2", usage(1e-19, currency="XTS"))
    got = raw_list(api)["c2-tiny"]
    assert got["spent"]["amount"] == Decimal("1e-18")
    assert got["remaining"]["amount"] == 0 and got["spent_state"] is True
    assert api.ws("DELETE", "/budgets/c2-tiny", "admin").status == 204
