-- 0060 — a stay keeps the stats of its dispatch's last Job attempt, whichever is collected first
-- (sy-item-run-keeps-job-stats, review finding late-job-stats-missing).
--
-- 0059 wrote the first stats it was given, once. A dispatch may run several Jobs (attempt 0, then
-- one per capacity failover), collected and deleted in any order: once the last one is gone, no
-- Job in the cluster says that an earlier one, still there, was not the last. stats_attempt keeps
-- on the stay's run the highest attempt whose final result was read after the stay ended, one
-- with no stats too, so an earlier attempt read later changes nothing. It is NULL where no Job
-- was read so (the outcome that ended the stay brought its stats, or 0059 wrote them): stats
-- already there are then left as they are.
--
-- stats_on_stay with an attempt takes over from 0059's, which stays for a kernel of the release
-- before. As 0059's it writes only on the dispatch's latest run, once left, and not while the
-- item is in the decision on a request that interrupted it. Answers whether it wrote.
--
-- Reverses with (the function, the column and its migration record in one transaction):
--   BEGIN;
--   DROP FUNCTION IF EXISTS sortyard.stats_on_stay(text, text, integer, integer, jsonb);
--   ALTER TABLE sortyard.item_run DROP COLUMN IF EXISTS stats_attempt;
--   DELETE FROM sortyard.schema_migration WHERE version = '0060_stats_of_the_last_attempt';
--   COMMIT;
ALTER TABLE sortyard.item_run
    ADD COLUMN stats_attempt integer CHECK (stats_attempt >= 0);

CREATE FUNCTION sortyard.stats_on_stay(
    tenant text, the_item text, the_dispatch integer, the_attempt integer, the_stats jsonb
) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE
    current_run integer;
    given jsonb := CASE WHEN the_stats = '{}'::jsonb THEN '{}'::jsonb
                        ELSE jsonb_build_object('stats', the_stats) END;
    wrote boolean;
BEGIN
    -- The item's row first, as record_item_transition takes it: no transition runs meanwhile.
    SELECT i.sequence INTO current_run FROM sortyard.item AS i
        WHERE i.workspace_id = tenant AND i.id = the_item FOR UPDATE;
    PERFORM set_config('sortyard.recording_transition', 'on', true);
    UPDATE sortyard.item_run AS r
        SET detail = (COALESCE(r.detail, '{}'::jsonb) - 'stats') || given,
            stats_attempt = the_attempt
        WHERE r.workspace_id = tenant AND r.item_id = the_item
          AND r.sequence = (
              SELECT max(s.sequence) FROM sortyard.item_run AS s
              WHERE s.workspace_id = tenant AND s.item_id = the_item
                AND s.dispatch = the_dispatch)
          AND r.left_at IS NOT NULL
          -- Stats there already give way only to a later attempt than the one that brought them.
          AND CASE WHEN COALESCE(r.detail, '{}'::jsonb) ? 'stats'
                   THEN COALESCE(the_attempt > r.stats_attempt, false)
                   ELSE the_attempt > COALESCE(r.stats_attempt, -1)
                        OR (the_attempt = r.stats_attempt AND given <> '{}'::jsonb) END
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
