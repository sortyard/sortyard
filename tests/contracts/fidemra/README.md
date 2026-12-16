# Fidemra (Walwarden API): the vendored fragment

`fragment.json` holds the one operation of Fidemra's REST API that Sortyard calls: the
read-only `listApprovedTeamMemory` (`GET /api/v1/teams/{teamSlug}/memory`, bearer with the
`memory:read` scope), its parameters, and the `ApprovedTeamMemoryPage` it answers with. The
fake Fidemra (`tests/fake_fidemra.py`) and the adapter (`src/sortyard/memory/fidemra.py`) are
both held to it by `tests/test_fidemra_contract.py` (sy-brief-fidemra-lessons).

- Source: <https://github.com/noncelogic/fidemra>
- File: `apps/web/public/openapi/walwarden.v1.json`
- Commit: `4d3ca00d381269a2e6a5fd903333f6afc934ce7d`

What is kept: the operation, its parameters (`teamSlug` in the path; `project`, `query`,
`asOf`, `limit` and `cursor` in the query: Sortyard sends `project`, `limit` and `cursor`
only), its responses, and the component schemas they refer to (`ApprovedTeamMemoryPage`,
`ApprovedTeamMemoryEntry`, `ApprovedTeamMemorySourceRef`, `Error`). Descriptions and examples
are dropped.

How it was cut: the source repository is private, and no build that vendored this file
(2026-12-16) could read it (the raw file and the API answer 404 without a Fidemra-side
credential). The fragment was first written from the contract as the item's spec of record
states it, then brought to the pinned source as its reviews and the lead's direction of
2026-12-16 read that source: `limit` is 1..50 (a page holds at most 50 entries), a cursor is
up to 1024 characters, a terminal page leaves `nextCursor` out (a null one is no cursor),
`applicability` may be null, the query also documents `query` and `asOf`, `kind` is one of
`workflow`, `correction`, `debugging_pattern` and `gotcha`, and each entry requires `sourceId`
and `sourceRefs`, 1 to 8 structured references (objects); `publishedAt` may carry more than
six fractional digits (the adapter and the brief keep them all). Still not compared with the
source byte for byte: the patterns of `teamSlug` and `project`, the schemas of `query` and
`asOf` beyond their type, and the fields of a source reference (`ApprovedTeamMemorySourceRef`
holds it to a non-empty object). To refresh: replace the operation and the schemas with the
published ones at the commit above (or a newer one, then update it), and run
`pytest tests/test_fidemra_contract.py`: the fake and the adapter must agree with whatever the
source says (`KINDS`, `SOURCE_REFS`, `PAGE_MAX` and `CURSOR_MAX` in `sortyard.memory.fidemra`).
A new call needs its operation added here first: the fake refuses any request the fragment
does not document.
