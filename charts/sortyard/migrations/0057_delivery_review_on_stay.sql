-- 0057 — a delivery review's disposition and evidence on its own stay (sy-noncode-delivery-jobs).
--
-- delivery_review_on_stay writes `delivery_review` (the review's disposition, dispatch, what it
-- asked, and the reviewer's masked reason under `review_reason`) on the detail of the item's
-- current run, only while that run is the open stay of `dispatch`. The one delivery writer
-- calls it inside the transaction that commits the disposition onto the item's spec (R9), so a
-- withdrawal that closes the stay before the workflow reads its outcome never loses the
-- reason. getItemFindings serves it; every other item read withholds `review_reason` (R7).
--
-- Reverses with (the function and its migration record in one transaction):
--   BEGIN;
--   DROP FUNCTION IF EXISTS sortyard.delivery_review_on_stay(text, text, integer, jsonb);
--   DELETE FROM sortyard.schema_migration WHERE version = '0057_delivery_review_on_stay';
--   COMMIT;
CREATE FUNCTION sortyard.delivery_review_on_stay(
    tenant text, the_item text, the_dispatch integer, the_review jsonb
) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('sortyard.recording_transition', 'on', true);
    UPDATE sortyard.item_run AS r
        SET detail = COALESCE(r.detail, '{}'::jsonb)
            || jsonb_build_object('delivery_review', the_review)
        FROM sortyard.item AS i
        WHERE i.workspace_id = tenant AND i.id = the_item
          AND r.workspace_id = i.workspace_id AND r.item_id = i.id AND r.sequence = i.sequence
          AND r.dispatch = the_dispatch AND r.left_at IS NULL;
    PERFORM set_config('sortyard.recording_transition', 'off', true);
END
$$;
