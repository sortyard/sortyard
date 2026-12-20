"""Acceptance: `sortyard-backlog`, the backlog's command line (SORTYARD-275, SY-DEC-021).

Every command runs against the real API service in-process (tests/api_harness.py), through the
public API only, with the URL, workspace and token from the environment:

- `add` creates entries from TOML and YAML files and says, per file, created, same or why the
  API refused; one refusal makes it exit 1.
- `list` prints a project's entries in rank order across pages, with the item's state once
  admitted; `show` prints an entry as YAML; `rank` moves one; `admit` prints the item or the
  admission's reasons; `drop` keeps the reason. Each refusal exits 1; usage exits 2.
- `--json` prints the API's answers as JSON.
- Any answer but a 2xx is a refusal: a redirect is not followed and a cut-off body is not
  read as one. An entry file that is not JSON-shaped (a date) is refused alone.
- The token is never printed, not even when an error body or a usage error echoes it.
"""

from __future__ import annotations

import functools
import http.server
import io
import json
import pathlib
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
import yaml
from psycopg.types.json import Jsonb

from sortyard.api import handlers
from sortyard.kernel import capabilities
from sortyard.kernel.ledger import Ledger
from sortyard.services import backlog
from tests.api_harness import WS, Api, FakeStarts, running_api
from tests.pg import requires_postgres
from tests.test_tracker_view import enter

LANE = capabilities.load(capabilities.example_text())
SPEC: dict[str, Any] = {
    "outcome": "the command line drives the backlog",
    "runner": "local-agent",
    "acceptance": [{"test": "tests/test_backlog_cli.py", "name": "it is used"}],
}


@pytest.fixture(scope="module")
def api() -> Iterator[Api]:
    yield from running_api(kernel=handlers.Kernel({LANE.name: LANE}, FakeStarts()))


@pytest.fixture
def cli(api: Api, monkeypatch: pytest.MonkeyPatch) -> Any:
    return lambda *argv: run(monkeypatch, api.base, api.tokens["operator"], *argv)


def run(
    monkeypatch: pytest.MonkeyPatch, base: str, token: str, *argv: str, workspace: str = WS
) -> tuple[int, str, str]:
    monkeypatch.setenv("SORTYARD_URL", base)
    monkeypatch.setenv("SORTYARD_WORKSPACE", workspace)
    monkeypatch.setenv("SORTYARD_TOKEN", token)
    out, err = io.StringIO(), io.StringIO()
    code = backlog.main(list(argv), stdout=out, stderr=err)
    assert token not in out.getvalue() + err.getvalue()
    return code, out.getvalue(), err.getvalue()


def write(tmp_path: pathlib.Path, eid: str, suffix: str = ".yaml", **extra: Any) -> str:
    doc = {"id": eid, "project": "proj-b", "title": f"Entry {eid}", "spec": SPEC, **extra}
    path = tmp_path / f"{eid}{suffix}"
    if suffix == ".toml":
        spec = SPEC["acceptance"][0]
        path.write_text(
            f'id = "{eid}"\nproject = "proj-b"\ntitle = "Entry {eid}"\n'
            f'[spec]\noutcome = "{SPEC["outcome"]}"\nrunner = "{SPEC["runner"]}"\n'
            f'[[spec.acceptance]]\ntest = "{spec["test"]}"\nname = "{spec["name"]}"\n'
        )
    else:
        path.write_text(yaml.safe_dump(doc))
    return str(path)


@requires_postgres
def test_add_creates_reports_same_and_refusals(cli: Any, tmp_path: pathlib.Path) -> None:
    yaml_file = write(tmp_path, "cli-add-1", lane="example", blocked_by=["item-1"])
    toml_file = write(tmp_path, "cli-add-2", ".toml")
    code, out, _ = cli("add", yaml_file, toml_file)
    assert code == 0, out
    assert out.splitlines() == [
        f"{yaml_file}: created cli-add-1",
        f"{toml_file}: created cli-add-2",
    ]
    different = write(tmp_path, "cli-add-1", ".yml", title="Another title")
    code, out, _ = cli("add", yaml_file, different)
    assert code == 1
    assert out.splitlines()[0] == f"{yaml_file}: same cli-add-1"
    assert out.splitlines()[1].startswith(f"{different}: refused 409 different")
    code, out, _ = cli("--json", "add", toml_file)
    assert code == 0 and json.loads(out)[0]["result"] == "same"
    assert cli("add", str(tmp_path / "missing.yaml"))[0] == 2
    dated = tmp_path / "dated.yaml"
    dated.write_text("id: cli-dated\nproject: proj-b\ntitle: 2026-11-30\n")
    code, out, _ = cli("add", str(dated), write(tmp_path, "cli-add-3"))
    assert code == 2
    assert out.splitlines()[0].startswith(f"{dated}: unreadable")
    assert out.splitlines()[1].endswith("created cli-add-3")


@requires_postgres
def test_list_follows_pages_in_rank_order_and_rank_moves(
    cli: Any, api: Api, tmp_path: pathlib.Path
) -> None:
    ids = [f"cli-ls-{n}" for n in range(55)]  # more than one page (the API's default is 50)
    # Written straight to the table, in rank order: `add` is tested above, one request each.
    with api.db() as conn:
        conn.execute(
            "INSERT INTO sortyard.backlog_entry"
            " (workspace_id, id, project_id, title, spec, rank, source, created_hash)"
            " SELECT %s, id, 'proj-b', 'Entry ' || id, %s, 1e6 + n, 'native', 'seeded'"
            " FROM unnest(%s::text[]) WITH ORDINALITY AS t (id, n)",
            [WS, Jsonb(SPEC), ids],
        )

    def listed(*argv: str) -> list[list[str]]:
        code, out, _ = cli("list", "--project", "proj-b", *argv)
        assert code == 0, out
        return [line.split() for line in out.splitlines() if "cli-ls-" in line]

    assert [row[1] for row in listed()] == ids
    assert listed()[0][2:4] == ["open", "-"]
    assert cli("rank", "cli-ls-54", "--top") == (0, "ranked cli-ls-54\n", "")
    assert cli("rank", "cli-ls-0", "--after", "cli-ls-2")[0] == 0
    assert cli("rank", "cli-ls-1", "--bottom")[0] == 0
    assert cli("rank", "cli-ls-3", "--before", "cli-ls-2")[0] == 0
    order = [row[1] for row in listed("--state", "open")]
    assert order[:5] == ["cli-ls-54", "cli-ls-3", "cli-ls-2", "cli-ls-0", "cli-ls-4"]
    assert order[-1] == "cli-ls-1"
    code, out, err = cli("rank", "cli-ls-3", "--before", "cli-ls-missing")
    assert (code, out) == (1, "") and err.startswith("409 anchor")
    code, out, _ = cli("--json", "list", "--project", "proj-b")
    assert code == 0 and len([e for e in json.loads(out) if e["id"] in ids]) == 55
    with pytest.raises(SystemExit) as usage:
        cli("rank", "cli-ls-3", "--top", "--bottom")
    assert usage.value.code == 2


@requires_postgres
def test_show_admit_and_drop(cli: Any, api: Api, tmp_path: pathlib.Path) -> None:
    ready = write(tmp_path, "cli-ad-1", lane="example", repository="example/app")
    assert cli("add", ready, write(tmp_path, "cli-ad-2"), write(tmp_path, "cli-dr-1"))[0] == 0
    code, out, _ = cli("show", "cli-ad-1")
    assert code == 0 and yaml.safe_load(out)["spec"] == SPEC
    assert cli("show", "cli-missing")[0] == 1
    # A refused admission names the kernel's reasons and leaves the entry open.
    code, out, err = cli("admit", "cli-ad-2", "--lane", "no-lane", "--repository", "example/app")
    assert (code, out) == (1, "")
    assert err.startswith("422 admission") and "  unknown-lane" in err
    code, _, err = cli("admit", "cli-ad-1", "--lane=")  # forwarded, not dropped
    assert code == 1 and err.startswith("422 invalid"), err
    code, out, _ = cli(
        "admit", "cli-ad-1", "--need", "secret:EXAMPLE_DEPLOY_TOKEN", "--base", "dev"
    )
    assert code == 0, out
    item = yaml.safe_load(out)
    assert (item["id"], item["base"], item["needs"]) == (
        "cli-ad-1",
        "dev",
        ["secret:EXAMPLE_DEPLOY_TOKEN"],
    )
    code, out, _ = cli("--json", "admit", "cli-ad-1")
    assert code == 0 and json.loads(out)["entry"]["state"] == "admitted"
    ledger = Ledger(functools.partial(psycopg.connect, api.conninfo))
    enter(ledger, "cli-ad-1", 1, "admitted", datetime.now(UTC))
    code, out, _ = cli("list", "--project", "proj-b", "--state", "admitted")
    assert code == 0 and "cli-ad-1  admitted  example" in out and "[item admitted]" in out
    assert "cli-ad-2" not in out, "an open entry is not an admitted one"
    assert cli("drop", "cli-dr-1", "--reason", "a duplicate") == (0, "dropped cli-dr-1\n", "")
    assert yaml.safe_load(cli("show", "cli-dr-1")[1])["drop_reason"] == "a duplicate"
    code, _, err = cli("drop", "cli-dr-1", "--reason", "again")
    assert code == 1 and err.startswith("409 state")
    code, _, err = cli("--json", "drop", "cli-ad-1", "--reason", "late")
    assert code == 1 and json.loads(err)["reason_code"] == "state"


@requires_postgres
def test_a_refused_token_is_not_printed(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    code, _, err = run(monkeypatch, api.base, "not-a-token", "show", "cli-ad-1")
    assert code == 1 and err.startswith("401")


class StandIn(http.server.BaseHTTPRequestHandler):
    """A server answering what the API never should: an error echoing the request's headers
    (as a careless proxy might), a redirect, and a body cut off mid-way."""

    seen: list[str] = []  # noqa: RUF012 (every request's path, the redirect target's included)

    def do_GET(self) -> None:
        self.seen.append(self.path)
        if self.path.endswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/landing")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        echoed = str(self.headers)
        body = json.dumps({"title": "Echo", "detail": echoed, "reasons": [echoed]}).encode()
        self.send_response(502)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body) + 100 * self.path.endswith("/cut")))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def stand_in() -> Iterator[str]:
    server = http.server.HTTPServer(("127.0.0.1", 0), StandIn)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    StandIn.seen.clear()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_the_token_is_masked_in_errors_that_echo_it(
    monkeypatch: pytest.MonkeyPatch, stand_in: str, capsys: pytest.CaptureFixture[str]
) -> None:
    token = "secret-token-275"
    for argv in (["show", "x"], ["--json", "show", "x"], ["list", "--project", "p"]):
        code, _, err = run(monkeypatch, stand_in, token, *argv)
        assert code == 1 and "Bearer [token]" in err, err
    with pytest.raises(SystemExit) as usage:
        run(monkeypatch, stand_in, token, "show", "x", token)  # the token passed by mistake
    assert usage.value.code == 2
    err = capsys.readouterr().err
    assert token not in err and "[token]" in err


def test_a_redirect_or_a_cut_off_body_is_a_refusal(
    monkeypatch: pytest.MonkeyPatch, stand_in: str
) -> None:
    code, out, err = run(monkeypatch, stand_in, "tok-275", "show", "redirect")
    assert (code, out) == (1, "") and err.startswith("302"), err
    assert not [path for path in StandIn.seen if "landing" in path], "no redirect is followed"
    code, out, err = run(monkeypatch, stand_in, "tok-275", "show", "cut")
    assert (code, out) == (1, "") and "IncompleteRead" in err, err
    assert run(monkeypatch, stand_in, "tok-275", "show", "x", workspace="ws/a")[0] == 1
    assert StandIn.seen[-1] == "/v1/workspaces/ws%2Fa/backlog/x", "one path segment"


def test_missing_settings_are_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SORTYARD_URL", "http://127.0.0.1:9")
    monkeypatch.delenv("SORTYARD_WORKSPACE", raising=False)
    monkeypatch.delenv("SORTYARD_TOKEN", raising=False)
    err = io.StringIO()
    assert backlog.main(["list", "--project", "p"], stdout=io.StringIO(), stderr=err) == 2
    assert "SORTYARD_WORKSPACE, SORTYARD_TOKEN" in err.getvalue()


@requires_postgres
def test_unpickable_lists_every_entry_with_no_runner_and_changes_nothing(
    cli: Any, api: Api
) -> None:
    """sy-backlog-refuses-unpickable: entries written before the backlog refused them are
    reported, not changed."""
    bare = {k: v for k, v in SPEC.items() if k != "runner"}
    rows = [
        ("cli-up-bare", bare, "open"),
        ("cli-up-runner", SPEC, "open"),
        ("cli-up-parked", {**bare, "parked": True}, "open"),
        ("cli-up-dropped", bare, "dropped"),
        ("cli-up-blank", {**bare, "parked": "  "}, "open"),
        ("cli-up-held", {**bare, "held": "for a person"}, "open"),
        ("cli-up-blank-runner", {**bare, "runner": " "}, "open"),
    ]
    with api.db() as conn:
        for n, (eid, spec, state) in enumerate(rows):
            conn.execute(
                "INSERT INTO sortyard.backlog_entry (workspace_id, id, project_id, title, spec,"
                " rank, state, drop_reason, source, created_hash)"
                " VALUES (%s, %s, 'proj-b', %s, %s, %s, %s, %s, 'native', 'seeded')",
                [
                    WS,
                    eid,
                    f"Entry {eid}",
                    Jsonb(spec),
                    2e6 + n,
                    state,
                    "done" if state == "dropped" else None,
                ],
            )
    code, out, _ = cli("--json", "unpickable", "--project", "proj-b")
    assert code == 0, out
    # Every entry with no runner, whatever its state or parking (the inventory).
    assert sorted(each["id"] for each in json.loads(out)) == sorted(
        [
            "cli-up-bare",
            "cli-up-parked",
            "cli-up-dropped",
            "cli-up-blank",
            "cli-up-held",
            "cli-up-blank-runner",
        ]
    )
    with api.db() as conn:
        kept = conn.execute(
            "SELECT spec FROM sortyard.backlog_entry WHERE id = 'cli-up-bare'"
        ).fetchone()
    assert kept is not None and kept[0] == bare, "nothing is changed"
