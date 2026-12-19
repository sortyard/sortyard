-- 0054 — a stay's run records the brief its Job was given (sy-review-refusal-plain-brief).
--
-- brief_on_stay writes `brief` (today only "plain": the one review after a review of the same
-- head that Codex refused) on the detail of the item's current run, only while that run is
-- the open stay of `dispatch`: a write for a stay the item has left changes nothing. The runs
-- API serves it with the rest of the stay's detail. With it, `plain_ids`: the IDs the plain
-- brief issued, each with its source round, index and recorded key, the one map the Job's reply
-- is read through; every item read serves it by blocking kind only (FOUND).
--
-- Reverses with (the function and its migration record in one transaction):
--   BEGIN;
--   DROP FUNCTION IF EXISTS sortyard.brief_on_stay(text, text, integer, text, jsonb);
--   DELETE FROM sortyard.schema_migration WHERE version = '0054_brief_on_stay';
--   COMMIT;
CREATE FUNCTION sortyard.brief_on_stay(
    tenant text, the_item text, the_dispatch integer, the_brief text, the_ids jsonb
) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('sortyard.recording_transition', 'on', true);
    UPDATE sortyard.item_run AS r
        SET detail = COALESCE(r.detail, '{}'::jsonb)
            || jsonb_build_object('brief', the_brief, 'plain_ids', the_ids)
        FROM sortyard.item AS i
        WHERE i.workspace_id = tenant AND i.id = the_item
          AND r.workspace_id = i.workspace_id AND r.item_id = i.id AND r.sequence = i.sequence
          AND r.dispatch = the_dispatch AND r.left_at IS NULL;
    PERFORM set_config('sortyard.recording_transition', 'off', true);
END
$$;
