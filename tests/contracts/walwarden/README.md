# Walwarden snapshot

What walwarden's two sites served on 2026-11-28 (about 19:20 UTC), with `main` of
noncelogic/walwarden at `a12e0dd6cabb923c70bcf89b39a12736d68c5f98`. `tests/fake_site.py`
(`snapshot`) serves it, and `tests/test_release_contract.py` holds the shipped contract
(`src/sortyard/release/contracts/walwarden.toml`) to it: the contract must pass on what the sites
really serve, and its robots.txt lines must be exactly the lines served.

- `web/robots.txt`, `web/sitemap.xml`, `web/health.json`: `https://walwarden.com/robots.txt`,
  `/sitemap.xml` and `/api/health`, byte for byte.
- `web/home-footer.html`: an excerpt of `https://walwarden.com/`, the footer's brand group
  (`data-walwarden-field="footer-brand-group"`) only, which holds the commit chip
  (`footer-commit-sha`, `a12e0dd`). Kept as a record; the prober does not read it. The rest of the page (225 KB) is not kept.
- `docs/robots.txt`, `docs/sitemap.xml`: `https://docs.walwarden.com/robots.txt` and
  `/sitemap.xml`, byte for byte.
- `manifest.json`: each file's path, its `Content-Type` and the `CF-RAY` it was served with.
  Every answer was a 200 with `server: cloudflare`.
- Not here: `/commit.txt`, which the contract reads the commit from. walwarden does not serve it
  yet (WALWARDEN-248); `snapshot(site, edge=..., commit=sha)` adds it for the tests that need it.

Taken with `curl -s -D headers -o body <url>` (no redirects followed). To refresh it, take the same
files again, update the commit above, and update the contract if the sites changed.
