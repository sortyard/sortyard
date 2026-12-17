-- 0051 — requests for a console view (owner intent I96; sy-api-view-requests-v2).
--
-- A person asks for a new view, or a change to an existing one (base_view_id: a stored or a
-- built-in view's id), in words (prompt). The request is pending until an answer is recorded
-- (src/sortyard/api/view_requests.py, record_answer: the store call the kernel's view agent
-- uses): answered with a draft spec that passed the check saveView applies, or failed with
-- every reason that check gave. An answer is never a saved view: it writes no console_view row.
--
-- seq orders the requests (newest first in listViewRequests). requested_by is the actor that
-- filed it, as the audit log records actors.
--
-- Reverses with (the schema and its migration record in one transaction, so a later migrate.sh
-- applies 0051 again rather than skipping it):
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.console_view_request;
--   DELETE FROM sortyard.schema_migration WHERE version = '0051_console_view_request';
--   COMMIT;
CREATE TABLE sortyard.console_view_request (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    id text NOT NULL CHECK (id ~ '^vr-[0-9a-f]{32}$'),
    seq bigint GENERATED ALWAYS AS IDENTITY,
    prompt text NOT NULL CHECK (btrim(prompt) <> ''),
    base_view_id text CHECK (base_view_id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    state text NOT NULL CHECK (state IN ('pending', 'answered', 'failed')),
    -- The draft spec of an answered request; null otherwise.
    answer_spec jsonb CHECK (jsonb_typeof(answer_spec) = 'object'),
    -- Every reason a failed request's draft was refused; null otherwise.
    reasons jsonb CHECK (jsonb_typeof(reasons) = 'array'),
    CHECK ((state = 'pending' AND answer_spec IS NULL AND reasons IS NULL)
        OR (state = 'answered' AND answer_spec IS NOT NULL AND reasons IS NULL)
        OR (state = 'failed' AND answer_spec IS NULL AND reasons IS NOT NULL)),
    requested_by jsonb NOT NULL CHECK (jsonb_typeof(requested_by) = 'object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    answered_at timestamptz,
    CHECK ((state = 'pending') = (answered_at IS NULL)),
    PRIMARY KEY (workspace_id, id),
    UNIQUE (seq)
);
CREATE INDEX console_view_request_newest ON sortyard.console_view_request (workspace_id, seq DESC);
