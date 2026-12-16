# Fidemra (Walwarden API): the vendored fragment

`fragment.json` holds the one operation of Fidemra's REST API that Sortyard calls: the
read-only `listApprovedTeamMemory` (`GET /api/v1/teams/{teamSlug}/memory`, bearer with the
`memory:read` scope), its parameters, and the `ApprovedTeamMemoryPage` it answers with. The
fake Fidemra (`tests/fake_fidemra.py`) and the adapter (`src/sortyard/memory/fidemra.py`) are
both held to it by `tests/test_fidemra_contract.py` (sy-brief-fidemra-lessons).

- Source: <https://github.com/noncelogic/fidemra>
- File: `apps/web/public/openapi/walwarden.v1.json`
- Commit: `4d3ca00d381269a2e6a5fd903333f6afc934ce7d`

What is kept: the operation, its parameters (`teamSlug` in the path; `project`, `limit` and
`cursor` in the query), its responses, and the component schemas they refer to
(`ApprovedTeamMemoryPage`, `ApprovedTeamMemoryEntry`, `Error`). Descriptions and examples are
dropped.

How it was cut: the source repository is private, and the build that vendored this file
(2026-12-16) could not read it (the raw file answered 404 without a Fidemra-side credential).
The fragment was therefore written from the contract as the item's spec of record states it
(operation, path, query, scope, `entries` / `nextCursor` / `truncated`, and the entry fields
`memoryId`, `kind`, `title`, `lesson`, `applicability`, `publishedAt`, `sourceUpdatedAt`).
The patterns of `teamSlug` and `project`, the bounds of `limit` and `cursor`, and the `kind`
enum are this cut's, not yet compared with the source. To refresh: replace the operation and
the three schemas with the published ones at the commit above (or a newer one, then update
it), and run `pytest tests/test_fidemra_contract.py`: the fake and the adapter must agree with
whatever the source says. A new call needs its operation added here first: the fake refuses
any request the fragment does not document.
