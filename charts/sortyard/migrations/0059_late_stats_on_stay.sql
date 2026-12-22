-- 0059 — a stay that ended before its Job's result was read keeps that Job's stats
-- (sy-item-run-keeps-job-stats).
--
-- A Job's stats reach its stay with the outcome that ends the stay (`left_detail`, 0015). A stay
-- that ended first (its limit, a withdrawal, a person's answer) has no outcome to bring them:
-- the launcher reads that Job's result later, as it collects it before deleting it.
-- stats_on_stay then writes them as `stats` on the detail of the stay of `the_dispatch`: its
-- latest run, only once that run was left, and only when it holds none (a repeated read, or one
-- after the outcome brought them, changes nothing). While the item is in the decision on a
-- request that interrupted the stay, the stay may still resume (as a new run of the same
-- dispatch, which its outcome closes with the stats), so nothing is written yet: a later read
-- writes it. Answers whether it wrote.
--
-- Reverses with (the function and its migration record in one transaction):
--   BEGIN;
--   DROP FUNCTION IF EXISTS sortyard.stats_on_stay(text, text, integer, jsonb);
--   DELETE FROM sortyard.schema_migration WHERE version = '0059_late_stats_on_stay';
--   COMMIT;
CREATE FUNCTION sortyard.stats_on_stay(
    tenant text, the_item text, the_dispatch integer, the_stats jsonb
) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE
    current_run integer;
    wrote boolean;
BEGIN
    -- The item's row first, as record_item_transition takes it: no transition runs meanwhile.
    SELECT i.sequence INTO current_run FROM sortyard.item AS i
        WHERE i.workspace_id = tenant AND i.id = the_item FOR UPDATE;
    PERFORM set_config('sortyard.recording_transition', 'on', true);
    UPDATE sortyard.item_run AS r
        SET detail = COALESCE(r.detail, '{}'::jsonb) || jsonb_build_object('stats', the_stats)
        WHERE r.workspace_id = tenant AND r.item_id = the_item
          AND r.sequence = (
              SELECT max(s.sequence) FROM sortyard.item_run AS s
              WHERE s.workspace_id = tenant AND s.item_id = the_item
                AND s.dispatch = the_dispatch)
          AND r.left_at IS NOT NULL
          AND NOT COALESCE(r.detail, '{}'::jsonb) ? 'stats'
          AND NOT EXISTS (
              SELECT 1 FROM sortyard.item_run AS n
              WHERE n.workspace_id = tenant AND n.item_id = the_item
                AND n.sequence = r.sequence + 1 AND n.sequence = current_run
                AND n.cause = 'request' AND n.state_kind = 'decision');
    wrote := FOUND;
    PERFORM set_config('sortyard.recording_transition', 'off', true);
    RETURN wrote;
END
$$;
