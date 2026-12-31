-- 0062: the operator drain (0036) is taken out (sy-out-drain): nothing reads or writes its table.
--
-- The table is dropped only when it is empty, checked under a lock no write gets past. One with a
-- row (a drain in force when this ran) is left as it is, with its function, and the migration's
-- output names it; no release from this one on reads it, so work is dispatched all the same.
DO $$
BEGIN
    LOCK TABLE sortyard.drain IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM sortyard.drain) THEN
        RAISE WARNING 'sortyard.drain has rows: left in place, and read by nothing any more';
    ELSE
        DROP FUNCTION sortyard.drain_moved_deadline(text, text, integer, timestamptz);
        DROP TABLE sortyard.drain;
    END IF;
END
$$;
