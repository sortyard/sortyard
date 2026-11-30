-- 0006 — the backlog: work written down before it is admitted (SORTYARD-273, SY-DEC-021).
--
-- An entry is created, ranked and read in Sortyard (INTENTS I94: Sortyard keeps its own
-- backlog; Plane is at most an import, done outside this repository). Admitting an entry makes
-- an item under the entry's id, from its fields; the entry is then `admitted` and its rank no
-- longer orders anything: links are the only ordering of admitted items (HARNESS-V3 section
-- 3.2). Rank orders the open entries of one project; it is written under a per-project
-- advisory lock by the API (src/sortyard/api/handlers.py), and ties are broken by id.
--
-- Every write to this table is made by the API and recorded in the audit log and the ledger.
-- The tenant identifier is workspace_id, as on every table since 0001.
CREATE TABLE sortyard.backlog_entry (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    -- The id the item is admitted under, so it is also its branch name's tail.
    id text NOT NULL CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    project_id text NOT NULL,
    title text NOT NULL CHECK (title <> ''),
    -- The item's spec as admitItem takes it: an outcome and named acceptance tests, the rest
    -- handed to the worker as written. Admission checks it; the backlog stores it as written.
    spec jsonb NOT NULL CHECK (jsonb_typeof(spec) = 'object'),
    -- What admission needs that a backlog entry may not know yet.
    lane text,
    repository text,
    base text,
    risk_tier text,
    -- Ids of entries or items this one waits on; they become its links when it is admitted.
    blocked_by text[] NOT NULL DEFAULT '{}',
    -- The ordering key among the project's open entries: smaller is nearer the top.
    rank double precision NOT NULL,
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'admitted', 'dropped')),
    -- Why it was dropped: required for a dropped entry, absent otherwise.
    drop_reason text,
    -- Where the entry came from: `native`, or an importer's reference such as plane:WALWARDEN-12.
    source text NOT NULL CHECK (source <> ''),
    -- The sha256 of the create body as the API read it (defaults filled in). A create of the
    -- same id is compared with this, not with the entry as later changed: the same body
    -- answers the entry as it is, any other body is refused.
    created_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, id),
    CHECK ((state = 'dropped') = (drop_reason IS NOT NULL AND drop_reason <> ''))
);
CREATE INDEX ON sortyard.backlog_entry (workspace_id, project_id, state, rank, id);
