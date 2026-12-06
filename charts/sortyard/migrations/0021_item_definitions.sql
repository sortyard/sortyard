-- 0021 — an item pins the definitions it was admitted under (owner intent I112; DECISIONS.md
-- SY-DEC-040, first slice entry 3, sy-definitions-pinning).
--
-- Admission resolves the item's project's state table and decision policy from the registry
-- (sortyard.workflow, migration 0020: the project's latest version, else the workspace's, else
-- the image's) and writes, with the item's spec, which ones it runs under:
--   definitions      {"state-table": {scope, project_id, version}, "decision-policy": {...}};
--                    scope "default" with a null version is the image's file
--   merged_states    the states of its pinned table that mean a merged change: the only
--                    states that clear a blocked_by link on it (read by the scheduler, the
--                    queue and admission, for the blocker's own table)
--   decision_policy  the rules of the decision policy it pinned ({version, rules}): an
--                    adopted one, else the deployment's default as admission read it (the
--                    chart's kernel.decisionPolicy, else the image's); its decision step
--                    answers from it
-- The state table itself travels in the item's workflow from its start, as before.
-- Items admitted before this migration have NULL in all three and run as they always did: on
-- the table they started with, the deployment's policy and the image table's merged states.
ALTER TABLE sortyard.item_spec
    ADD COLUMN definitions jsonb CHECK (jsonb_typeof(definitions) = 'object'),
    ADD COLUMN merged_states text[],
    ADD COLUMN decision_policy jsonb CHECK (jsonb_typeof(decision_policy) = 'object');

-- What an item id was first resolved to, written (and committed) before its workflow is
-- started: a retried admission whose first answer was lost after the engine took the start
-- (its own transaction rolled back) pins what that workflow runs on, not what the registry
-- holds by then. The first row for an item wins; rows are never changed.
CREATE TABLE sortyard.item_pin (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    item_id text NOT NULL,
    definitions jsonb NOT NULL CHECK (jsonb_typeof(definitions) = 'object'),
    -- The state table the workflow was started on (sortyard.kernel.states.to_record), a lane's
    -- check-limit applied.
    table_record jsonb NOT NULL CHECK (jsonb_typeof(table_record) = 'object'),
    merged_states text[] NOT NULL,
    decision_policy jsonb NOT NULL CHECK (jsonb_typeof(decision_policy) = 'object'),
    pinned_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON sortyard.item_pin
    FOR EACH STATEMENT EXECUTE FUNCTION sortyard.refuse('rows are written once, before a start');
