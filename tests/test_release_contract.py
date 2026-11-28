"""The release prober's contracts, its HTTP client and its fake site are held to each other.

- The shipped walwarden contract passes on what walwarden's sites really served (the snapshot
  in `tests/contracts/walwarden/`, served by the fake), and its robots.txt lines are exactly the
  lines served, so the contract is neither looser nor stricter than the product.
- The real client, `HttpSite`, against the fake over real HTTP: it sends only what a read-only
  probe may send, never follows a redirect, reads any status as an answer, and turns no answer,
  a slow answer and a reply that is not HTTP into `NoAnswer`.
- The fake's strictness bites: a request a probe may not send is kept as a violation.
- The loader refuses a contract that would let a probe check less than it says.
"""

from __future__ import annotations

import contextlib
import json
import urllib.error
import urllib.request

import pytest

from sortyard.release.contract import ContractError, load, parse, shipped
from sortyard.release.prober import PASS, Target, probe
from sortyard.release.web import USER_AGENT, Answer, HttpSite, NoAnswer
from tests.fake_site import SNAPSHOT, FakeSite, Page, closed_port, serving, snapshot

CANDIDATE = "a12e0dd6cabb923c70bcf89b39a12736d68c5f98"


def test_the_shipped_contracts_load_and_name_https_hosts() -> None:
    assert "walwarden" in shipped()
    for product in shipped():
        contract = load(product)
        assert contract.product == product
        assert contract.source
        for site in contract.sites:
            assert site.live.startswith("https://"), (product, site.name)
    walwarden = load("walwarden")
    assert [(s.name, s.app, s.live) for s in walwarden.sites] == [
        ("web", "walwarden-web", "https://walwarden.com"),
        ("docs", "walwarden-docs", "https://docs.walwarden.com"),
    ]


@pytest.mark.parametrize("site", ["web", "docs"])
def test_the_walwarden_contract_says_what_the_site_serves(site: str) -> None:
    contract = load("walwarden")
    served = (SNAPSHOT / site / "robots.txt").read_text()
    robots = [c for c in contract.site(site).checks if c.lines_in_order]
    assert len(robots) == 1
    assert robots[0].path == "/robots.txt"
    assert list(robots[0].lines_in_order) == [
        ln.strip() for ln in served.splitlines() if ln.strip()
    ]
    # Every marker the contract asks for is in what the site served.
    manifest = json.loads((SNAPSHOT / "manifest.json").read_text())
    files = {entry["path"]: entry["file"] for entry in manifest[site]}
    for check in contract.site(site).checks:
        body = (SNAPSHOT / site / files[check.path]).read_text()
        for marker in check.contains:
            assert marker in body, (site, check.path, marker)


def test_the_walwarden_contract_holds_on_the_snapshot_live_and_at_an_origin() -> None:
    contract = load("walwarden")
    for site in ("web", "docs"):
        for mode, edge in (("live", True), ("override", False)):
            # As served today, without /commit.txt (WALWARDEN-248): only the commit fails.
            today = snapshot(site, edge=edge)
            # With the /commit.txt WALWARDEN-248 adds: it passes.
            soon = snapshot(site, edge=edge, commit=CANDIDATE)
            with serving(today) as url:
                result = probe(contract, HttpSite(), [Target(site, url, mode)], commit=CANDIDATE)
            assert [a.check for a in result.failed] == ["commit"], (site, mode, result.reason)
            with serving(soon) as url:
                result = probe(contract, HttpSite(), [Target(site, url, mode)], commit=CANDIDATE)
            assert result.verdict == PASS, (site, mode, result.reason)
            today.verify()
            soon.verify()


def test_the_client_reads_any_status_and_follows_no_redirect() -> None:
    fake = FakeSite(
        {
            "/moved": Page("", 301, {"Location": "/target"}),
            "/target": Page("here"),
            "/broken": Page("boom", 500, {"X-Thing": "Yes"}),
        }
    )
    client = HttpSite(timeout=2.0)
    with serving(fake) as url:
        moved = client.get(url + "/moved")
        broken = client.get(url + "/broken")
        missing = client.get(url + "/nowhere")
        ok = client.get(url + "/target")
    assert isinstance(moved, Answer) and moved.status == 301
    assert moved.headers["location"] == "/target"
    assert isinstance(broken, Answer)
    assert (broken.status, broken.body, broken.headers["x-thing"]) == (500, "boom", "Yes")
    assert isinstance(missing, Answer) and missing.status == 404
    assert isinstance(ok, Answer) and (ok.status, ok.body) == (200, "here")
    # /target was asked once, by the last call: the redirect was not followed.
    assert [path for _, path in fake.requests] == ["/moved", "/broken", "/nowhere", "/target"]
    fake.verify()


def test_no_answer_is_noanswer_never_an_exception() -> None:
    client = HttpSite(timeout=0.5)
    assert isinstance(client.get(closed_port() + "/"), NoAnswer)
    assert isinstance(client.get("ftp://example.invalid/"), NoAnswer)
    slow = FakeSite({"/": Page("late")}, delay=1.5)
    garbage = FakeSite({"/": Page("x")}, garbage=True)
    for fake in (slow, garbage):
        with serving(fake) as url:
            got = client.get(url + "/")
        assert isinstance(got, NoAnswer), got
        assert got.reason.startswith("no answer")
        fake.verify()


@pytest.mark.parametrize("status", [200, 404, 500])
@pytest.mark.parametrize("short_by", [1, 100])
def test_a_body_cut_short_of_its_content_length_is_noanswer(status: int, short_by: int) -> None:
    """The connection closes before the declared Content-Length arrived: what came is not the
    page, whatever its status, so it is `NoAnswer` and nothing is asserted on it."""
    body = "x" * 400
    whole = FakeSite({"/": Page(body, status)})
    cut = FakeSite({"/": Page(body, status)}, short_by=short_by)
    client = HttpSite(timeout=2.0)
    with serving(whole) as url:
        got = client.get(url + "/")
    assert isinstance(got, Answer) and (got.status, got.body) == (status, body)
    with serving(cut) as url:
        got = client.get(url + "/")
    assert isinstance(got, NoAnswer), got
    assert f"ended at {400 - short_by} of 400 bytes" in got.reason
    whole.verify()
    cut.verify()


def test_the_fake_keeps_what_a_probe_may_not_send() -> None:
    fake = FakeSite({"/": Page("hello")})
    with serving(fake) as url:
        for request in (
            urllib.request.Request(url + "/", method="POST", data=b"x", headers=_PROBE),
            urllib.request.Request(url + "/", headers={"User-Agent": "curl"}),
            urllib.request.Request(url + "/", headers={**_PROBE, "Authorization": "Bearer t"}),
        ):
            with contextlib.suppress(urllib.error.HTTPError):
                urllib.request.urlopen(request, timeout=2).read()
    assert len(fake.violations) == 4, fake.violations  # curl: no User-Agent, no no-cache
    with pytest.raises(AssertionError):
        fake.verify()


_PROBE = {"User-Agent": USER_AGENT, "Cache-Control": "no-cache"}

GOOD = """
product = "demo"
source = "a test"
[[site]]
name = "web"
live = "https://demo.example"
[site.commit]
path = "/commit.txt"
[[site.check]]
path = "/"
status = 200
contains = ["hello"]
lines_in_order = '''
one
two
'''
headers_present = ["CF-Ray"]
headers_equal = { Server = "cloudflare" }
"""


def test_the_loader_reads_every_field() -> None:
    contract = parse(GOOD)
    site = contract.site("web")
    assert (site.app, site.live) == ("web", "https://demo.example")
    check = site.checks[0]
    assert (check.path, check.status, check.when) == ("/", 200, "always")
    assert check.contains == ("hello",)
    assert check.lines_in_order == ("one", "two")
    assert check.headers_present == ("cf-ray",)
    assert check.headers_equal == (("server", "cloudflare"),)
    assert site.commit is not None and site.commit.path == "/commit.txt"
    with pytest.raises(ContractError, match="no site"):
        contract.site("docs")


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (('contains = ["hello"]', 'contians = ["hello"]'), "unknown keys"),
        (("status = 200", 'status = "200"'), "status"),
        (("status = 200", 'status = 200\nwhen = "sometimes"'), "when"),
        (('path = "/"\nstatus', 'path = "robots.txt"\nstatus'), "path"),
        # A commit is read whole from a plain-text path, never found by a pattern or a prefix.
        (('path = "/commit.txt"', "path = \"/\"\npattern = 'sha=([0-9a-f]+)?'"), "unknown keys"),
        (('path = "/commit.txt"', 'path = "/commit.txt"\nlength = 7'), "unknown keys"),
        (('path = "/commit.txt"', 'path = "commit.txt"'), "path"),
        (('live = "https://demo.example"', 'live = "demo.example"'), "origin"),
        (('name = "web"', 'name = "Web Site"'), "lowercase"),
        (('product = "demo"', 'product = ""'), "product"),
        (('contains = ["hello"]', 'contains = [""]'), "contains"),
    ],
)
def test_the_loader_refuses_what_would_check_less_than_it_says(
    change: tuple[str, str], said: str
) -> None:
    old, new = change
    assert old in GOOD
    with pytest.raises(ContractError, match=said):
        parse(GOOD.replace(old, new, 1))


def test_the_loader_refuses_a_contract_without_sites_or_checks() -> None:
    with pytest.raises(ContractError, match="at least one site"):
        parse('product = "demo"\nsource = "s"\n')
    with pytest.raises(ContractError, match="at least one check"):
        parse(
            'product = "demo"\nsource = "s"\n[[site]]\nname = "web"\nlive = "https://x.example"\n'
        )
    two = GOOD + GOOD[GOOD.index("[[site]]") :]
    with pytest.raises(ContractError, match="repeat"):
        parse(two)
    with pytest.raises(ContractError, match="not TOML"):
        parse("product = ")
    with pytest.raises(ContractError, match="no contract"):
        load("no-such-product")
