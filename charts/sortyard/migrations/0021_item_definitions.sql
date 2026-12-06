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
--   decision_policy  the rules of an adopted decision policy it pinned ({version, rules}),
--                    which its decision step answers from; NULL: the deployment's policy
--                    (the chart's kernel.decisionPolicy, else the image's)
-- The state table itself travels in the item's workflow from its start, as before.
-- Items admitted before this migration have NULL in all three and run as they always did: on
-- the table they started with, the deployment's policy and the image table's merged states.
ALTER TABLE sortyard.item_spec
    ADD COLUMN definitions jsonb CHECK (jsonb_typeof(definitions) = 'object'),
    ADD COLUMN merged_states text[],
    ADD COLUMN decision_policy jsonb CHECK (jsonb_typeof(decision_policy) = 'object');
