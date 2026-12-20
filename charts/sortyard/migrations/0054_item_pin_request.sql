-- 0054 — first-start recovery (sy-admission-first-start-recovery): an item's pin reserves the
-- request it was kept for, and follows the run the engine kept.
--
-- An admission commits its item's pin (migration 0021) before it starts the item's workflow. If
-- the engine takes the start and its answer is lost, the retry finds the pin; it must be the
-- same request, or two different specs or workflow markers would claim one run.
--   request      a digest of the admission request the pin was kept for (id, project, title,
--                lane, repository, spec, base, needs, blocked_by, risk tier, milestone,
--                replaces, scope): a retry with another digest is refused, nothing written.
--                NULL: a pin kept before this migration. Its workflow, if the engine has
--                one, cannot be shown to be a retry's (refused); if the engine has none, the
--                next start's request is recorded here once, committed before that start.
--   markers      the workflow markers the start was made with (merge_gate, ...): a retry the
--                installation would start with others is refused. NULL as for `request`.
--   legacy_start the engine kept a start no pin was kept for (one from before migration 0021
--                that landed between this admission's pin read and its start): the row is
--                then corrected once to what that run runs on, read from the engine's record
--                of the start (its table and markers; the image's definitions), so the pin
--                matches the engine's run. That is the only change a row ever takes; the
--                request it was kept for never changes.
--
-- Reverses with (the schema and its migration record in one transaction):
--   BEGIN;
--   DROP TRIGGER IF EXISTS legacy_start ON sortyard.item_pin;
--   DROP FUNCTION IF EXISTS sortyard.item_pin_legacy_start();
--   ALTER TABLE sortyard.item_pin DROP COLUMN request, DROP COLUMN markers,
--       DROP COLUMN legacy_start;
--   DROP TRIGGER IF EXISTS immutable ON sortyard.item_pin;
--   CREATE TRIGGER immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON sortyard.item_pin
--       FOR EACH STATEMENT EXECUTE FUNCTION sortyard.refuse('rows are written once, before a start');
--   DELETE FROM sortyard.schema_migration WHERE version = '0054_item_pin_request';
--   COMMIT;
ALTER TABLE sortyard.item_pin
    ADD COLUMN request text,
    ADD COLUMN markers jsonb CHECK (jsonb_typeof(markers) = 'object'),
    ADD COLUMN legacy_start boolean NOT NULL DEFAULT false;

DROP TRIGGER immutable ON sortyard.item_pin;
CREATE TRIGGER immutable BEFORE DELETE OR TRUNCATE ON sortyard.item_pin
    FOR EACH STATEMENT EXECUTE FUNCTION sortyard.refuse('rows are written once, before a start');

CREATE FUNCTION sortyard.item_pin_legacy_start() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- A pin kept without a request (before this migration) is reserved once for the request
    -- that next starts its workflow, before that start is sent; nothing else of it changes.
    IF OLD.request IS NULL AND NEW.request IS NOT NULL
        AND NOT OLD.legacy_start AND NOT NEW.legacy_start
        AND (NEW.workspace_id, NEW.item_id, NEW.pinned_at, NEW.definitions, NEW.table_record,
             NEW.merged_states, NEW.decision_policy) IS NOT DISTINCT FROM
            (OLD.workspace_id, OLD.item_id, OLD.pinned_at, OLD.definitions, OLD.table_record,
             OLD.merged_states, OLD.decision_policy)
        AND (OLD.markers IS NULL OR NEW.markers IS NOT DISTINCT FROM OLD.markers) THEN
        RETURN NEW;
    END IF;
    IF OLD.legacy_start OR NOT NEW.legacy_start
        OR (NEW.workspace_id, NEW.item_id, NEW.pinned_at) IS DISTINCT FROM
           (OLD.workspace_id, OLD.item_id, OLD.pinned_at)
        OR NEW.request IS DISTINCT FROM OLD.request THEN
        RAISE EXCEPTION 'sortyard.item_pin rows are written once, before a start: UPDATE refused'
            USING ERRCODE = 'feature_not_supported';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER legacy_start BEFORE UPDATE ON sortyard.item_pin
    FOR EACH ROW EXECUTE FUNCTION sortyard.item_pin_legacy_start();
