-- 0062 — the merge queue support is taken out (sy-out-merge-queue): its table goes, when empty.
--
-- sortyard.merge_queue_head (migration 0053) was written and read only for a pull request whose
-- base requires a GitHub merge queue. The release before reads it on no other merge, so it goes
-- on serving while this runs, and after a rollback. The table is locked, then checked: one that
-- holds rows is left as it is, and named in a warning.
--
-- Reverses with the CREATE TABLE of 0053 (the table held no rows).
DO $$
BEGIN
    LOCK TABLE sortyard.merge_queue_head IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM sortyard.merge_queue_head) THEN
        RAISE WARNING 'sortyard.merge_queue_head holds rows: left, not dropped';
        RETURN;
    END IF;
    DROP TABLE sortyard.merge_queue_head;
END
$$;
