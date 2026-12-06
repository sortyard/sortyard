# Findings — the item chain view (DESIGN §6.0, item sy-console-view-chain)

**Date:** 2026-12-06.
**Status:** partial. `src/sortyard/console/views/item.json` ships the item header and its stays,
using only what the Sortyard catalog can say today. The chain itself, shown as one Timeline, and
the two acceptance tests (`tests/test_console_views.py`, `console/src/views/item.test.tsx`) need
the catalog changes below first. A saved view holds no code, so the view cannot work around
them.

## What ships

- Route `/items/{item_id}`, bindings `getItem` → `/item` and `listItemRuns` → `/runs`. Both are
  viewer GETs (`get-operations.json`), and the view passes `tests/test_api_views.py`'s
  built-in view rules.
- Header: title, project, lane, repository, risk tier, state, owner, limit and reason (Stat), the
  admitted spec's outcome (Text) and acceptance (Table over `/item/spec/acceptance`).
- Stays: a **Table** over `/runs/items` (sequence, state, owner, dispatch, attempt, entered,
  left, cause). This stands in until the Timeline can bind to a list.

## What blocks the rest

### CV-01 — Timeline cannot bind to a list

**Against:** the catalog (`spec/console-catalog.schema.json` `$defs.Timeline`,
`console/src/catalog/components.tsx` `Timeline`, the API's view validator).
`entries` is a literal array of entries in the component. Each title, status, time and field can
be a `@path`, but the *number* of entries is fixed when the view is written. A view cannot say
"one line per element of `/runs/items`", and that is exactly what a stay timeline needs. Table
(`rows` + `key`) and Chart (`data` + FieldName `x`/`y`) already bind to lists. Timeline needs the
same: for example `rows: PathBinding` plus an entry template whose title, started_at, ended_at,
fields[].value/url and body are FieldNames into each row, and a status taken from a row field
through a fixed map (state_kind → running/done/error/pending, anything else absent). It also
needs a per-row nested list for the ledger events under each stay's body (`getItemTimeline`,
grouped per stay, or a body FieldName when the API returns events per stay).

### CV-02 — No console route for an item, so blocked_by/blocks cannot be links

**Against:** the catalog (`$defs.Route`, `$defs.RowRoute`) and the shell
(`console/src/shell/nav-items.ts`).
Route and RowRoute allow only `/overview` and `/settings`. Unmerged branch
`origin/sortyard/sy-console-catalog-board-3` (commit 1d9c1f7, "Board: cards link to
/items/{id}") adds `/items/{id}`. Also, `blocked_by` and `blocks` are lists of ids (strings).
Table rows are objects, so the list needs either a Table/Link list over scalar items or the API
returning `{id}` objects.

### CV-03 — (withdrawn) listItemRuns does carry the PR, checks and verdict

An earlier draft of this note said `listItemRuns` withholds a stay's review verdict, citing a
commit that is not on main. That was wrong. On main, a viewer's `listItemRuns` returns each
stay's recorded `detail`: the pull request number, the configured checks, the review `verdict` and
the blocking finding kinds where present (asserted in `tests/test_tracker_view.py`, the
`built`/`reviewed` details read back as a viewer). It withholds only what a check printed
(`output`) and worker prose. So the chain Timeline's PR, checks, verdict and findings fields can
come straight from each stay's `detail` once CV-01 lets a Timeline bind to `/runs/items`. Cost
stays a literal "not recorded" field: the kernel records no cost.

## Next

Land CV-01 and CV-02 as catalog items (schema, cases, Python validator, console component and
their tests). Then replace the `stays` Table in `item.json` with the Timeline and write the two
acceptance tests.

## Review findings on 4f08b79 (2026-12-06)

- **missing-stay-timeline, missing-ledger-events:** blocked on CV-01. Each needs a Timeline that
  binds to `/runs/items`, with a row template that reaches into each stay's nested `detail` (PR,
  checks, verdict, findings). It also needs a per-stay nested list for `getItemTimeline` events.
  That means catalog work in the schema, the Python validator, `components.tsx` and their tests.
  A saved view holds no code, so `item.json` cannot ship either finding on its own.
- **missing-dependency-links:** blocked on CV-02. `Route`/`RowRoute` still allow only `/overview` and
  `/settings`, and `blocked_by`/`blocks` are lists of strings, which no list component renders
  as links.
- **missing-rendering-test:** `console/src/views/item.test.tsx` checks the Timeline that CV-01
  adds. Written before CV-01, it would only test the stand-in Table.
- **missing-committed-bundle:** not caused by this change. SY-DEC-030 (2026-12-03) superseded the
  spec's "commit the rebuilt bundle and MANIFEST.json" (SY-DEC-023). `src/sortyard/console/static/`
  is gitignored, and CI and the Dockerfile build the bundle. Committing it would break that
  convention and bring back the cross-PR conflicts SY-DEC-030 removed. The spec should drop that
  clause, so no bundle is committed here.
