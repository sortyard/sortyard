"""Acceptance: the API serves the console bundle at /console/, without a token, and an install
with no built bundle says so there (SY-DEC-030).

The serving is tested on a bundle laid out as `npm run build` lays it out, in a temporary
directory: the real build is a build output, checked by tests/test_console_bundle.py and by
the image smoke in ci.yml."""

from __future__ import annotations

import gzip
import http.client
import json
import pathlib
import threading
from collections.abc import Iterator

import pytest

from sortyard.services import api

ASSET = "index.hash-AbCd1234.js"


@pytest.fixture
def built(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """A bundle as the build lays it out: index.html and a hashed asset, each with a .gz."""
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    files = {
        "index.html": b'<!doctype html><script type="module" src="./assets/'
        + ASSET.encode()
        + b'"></script>',
        f"assets/{ASSET}": b"console.log('sortyard console');\n" * 20,
    }
    for name, data in files.items():
        (static / name).write_bytes(data)
        (static / f"{name}.gz").write_bytes(gzip.compress(data))
    monkeypatch.setattr(api, "CONSOLE_ROOT", static)
    return static


def serve() -> Iterator[int]:
    def no_db() -> object:
        raise OSError("no database in this test")

    server = api.make_server(
        api.Config(host="127.0.0.1", port=0),
        connect=no_db,  # type: ignore[arg-type]
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def port(built: pathlib.Path) -> Iterator[int]:
    yield from serve()


def test_an_install_without_the_console_serves_the_rest_and_says_why(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pip install` from git carries no bundle: the API starts, and /console/ answers 503
    with the reason instead of failing."""
    monkeypatch.setattr(api, "CONSOLE_ROOT", tmp_path / "missing")
    for port in serve():
        for path in ("/console/", "/console/assets/index.hash-AbCd1234.js", "/console/x/y"):
            status, h, body = get(port, path)
            assert status == 503, (path, status)
            answer = json.loads(body)
            assert answer["error"] == "console_not_built" and "npm run build" in answer["detail"]
            assert h["X-Content-Type-Options"] == "nosniff"
        assert get(port, "/healthz")[0] == 200
        assert get(port, "/v1/workspaces/ws/tasks")[0] in (401, 403)


def get(port: int, path: str, **headers: str) -> tuple[int, http.client.HTTPMessage, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=headers)
        r = conn.getresponse()
        return r.status, r.headers, r.read()
    finally:
        conn.close()


def asset() -> str:
    return ASSET


def test_index_client_route_and_asset(port: int) -> None:
    index = (api.CONSOLE_ROOT / "index.html").read_bytes()
    for path in ("/console/", "/console/workspaces/x/tasks"):
        status, h, body = get(port, path)
        assert status == 200 and body == index
        assert h["Content-Security-Policy"].startswith("default-src 'self'")
        assert "frame-ancestors 'none'" in h["Content-Security-Policy"]
        assert h["X-Content-Type-Options"] == "nosniff"
        assert "immutable" not in h["Cache-Control"]
    name = asset()
    raw = (api.CONSOLE_ROOT / "assets" / name).read_bytes()
    status, h, body = get(port, f"/console/assets/{name}")
    assert status == 200 and body == raw and h.get("Content-Encoding") is None
    assert "immutable" in h["Cache-Control"]
    status, h, body = get(port, f"/console/assets/{name}", **{"Accept-Encoding": "gzip"})
    assert h["Content-Encoding"] == "gzip" and gzip.decompress(body) == raw
    assert h["Content-Type"].startswith("text/javascript")


@pytest.mark.parametrize(
    "path",
    [
        "/console/../services/api.py",
        "/console/%2e%2e/services/api.py",
        "/console/..%2fapi.py",
        "/console/assets/%2e%2e/%2e%2e/__init__.py",
        "/console/%252e%252e/x",
        "/console/%25252e%25252e/services/api.py",
        "/console/a%00b",
    ],
)
def test_traversal_is_404(port: int, path: str) -> None:
    assert get(port, path)[0] == 404


def test_v1_still_needs_token(port: int) -> None:
    status, _, _ = get(port, "/v1/workspaces/ws/tasks")
    assert status in (401, 403)
    assert get(port, "/healthz")[0] == 200


def test_an_asset_name_with_a_trailing_slash_is_a_client_route(port: int) -> None:
    index = (api.CONSOLE_ROOT / "index.html").read_bytes()
    status, h, body = get(port, f"/console/assets/{asset()}/")
    assert status == 200 and body == index
    assert "immutable" not in h["Cache-Control"]


@pytest.mark.parametrize("tail", ["/.", "/%2e", "/%2E/"])
def test_an_asset_name_followed_by_a_dot_segment_is_a_client_route(port: int, tail: str) -> None:
    index = (api.CONSOLE_ROOT / "index.html").read_bytes()
    status, h, body = get(port, f"/console/assets/{asset()}{tail}")
    assert status == 200 and body == index
    assert "immutable" not in h["Cache-Control"]


def test_an_empty_path_segment_is_a_client_route(port: int) -> None:
    index = (api.CONSOLE_ROOT / "index.html").read_bytes()
    for path in ("/console//workspaces/ws/tasks", "/console//", "/console///etc/passwd"):
        status, _, body = get(port, path)
        assert status == 200 and body == index


def test_only_content_hashed_names_are_immutable() -> None:
    assert api.HASHED_ASSET.match("assets/index.hash-DOiHJBWJ.js")
    assert api.HASHED_ASSET.match("assets/index.hash-DOdSeK7n.css")
    for plain in (
        "assets/logo-monochrome.svg",
        "assets/logo-original.svg",
        "assets/app-large-v2.js",
        "assets/logo-FreeDark.svg",
        "assets/logo-freedark.svg",
        "assets/logo-FREEDARK.svg",
    ):
        assert not api.HASHED_ASSET.match(plain)


def test_a_deeply_percent_encoded_client_route_is_index(port: int) -> None:
    index = (api.CONSOLE_ROOT / "index.html").read_bytes()
    status, _, body = get(port, "/console/search/%" + "25" * 12 + "41")
    assert status == 200 and body == index
    status, _, _ = get(port, "/console/%" + "25" * 30 + "2e%" + "25" * 30 + "2e/x")
    assert status == 404


def test_a_client_route_nested_one_level_per_escape_is_index(port: int) -> None:
    status, _, _ = get(port, "/console/search/" + "%253" * 7 + "%2534")
    assert status == 200
    status, _, _ = get(port, "/console/" + 2 * ("%" + "25" * 5000 + "2e") + "/x")
    assert status == 404


def test_decode_fully_resolves_escapes_formed_by_a_decoding() -> None:
    from sortyard.services.api import console_file, decode_fully

    assert decode_fully("%%32e") == "."
    assert console_file("%%32e%%32e/x") is None
