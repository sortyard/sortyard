-- 0015 — an owner keeps keys in its open stay's detail (sy-merge-refusal-reobserve).
--
-- The merge adapter counts GitHub's refusals of one head in the merging stay's detail
-- (`refusals`), so the count survives a restarted kernel and a fresh adapter: the observer
-- reads the stay's detail back with every open stay. keep_stay_detail merges `kept` into the
-- detail of the item's current run, and only while that run is the open stay of `dispatch`:
-- a write for a stay the item has left changes nothing. It is the one other writer of a run.
CREATE OR REPLACE FUNCTION sortyard.keep_stay_detail(
    tenant text, the_item text, the_dispatch integer, kept jsonb
) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE
    changed integer;
BEGIN
    IF jsonb_typeof(kept) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'sortyard.item_run: what a stay keeps is an object'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    PERFORM set_config('sortyard.recording_transition', 'on', true);
    UPDATE sortyard.item_run AS r SET detail = COALESCE(r.detail, '{}'::jsonb) || kept
        FROM sortyard.item AS i
        WHERE i.workspace_id = tenant AND i.id = the_item
          AND r.workspace_id = i.workspace_id AND r.item_id = i.id AND r.sequence = i.sequence
          AND r.dispatch = the_dispatch AND r.left_at IS NULL;
    GET DIAGNOSTICS changed = ROW_COUNT;
    PERFORM set_config('sortyard.recording_transition', 'off', true);
    RETURN changed > 0;
END
$$;
