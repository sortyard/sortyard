-- 0051 — the owner of every personal credential an Event names, as it was when the Event was
-- recorded (sy-notify-answer-api-v2, SY-DEC-042 (5).2, SY-DEC-028 (3)).
--
-- A personal credential's id is its owner's alone. The event routes (src/sortyard/api/events.py)
-- show one in an Event, or let a filter match it, only to the principal recorded here as its
-- owner when that Event was appended: never by the id's shape (its 8-hex owner field is a hash
-- prefix two principals can share) and never by the registry as it is now (a slot removed and
-- claimed again by another principal would hand it the first one's history). credential_owners
-- maps each personal id the Event's document names (as `slots._PERSONAL_IN_TEXT` finds one:
-- `<source>/<provider>/p-<8 hex>-<name>`, or its store name alone) to the full principal id
-- sortyard.model_credential records as its owner in the Event's workspace at the append; an id
-- it does not record, or a store name two owners' credentials carry, is left out, so it is
-- withheld from everyone. Events appended before this migration name no owner: every personal
-- id in them is withheld.
--
-- Reverses with (the schema and its migration record in one transaction, so a later migrate.sh
-- applies 0051 again rather than skipping it):
--   BEGIN;
--   DROP TRIGGER IF EXISTS event_credential_owners ON sortyard.event;
--   DROP FUNCTION IF EXISTS sortyard.event_credential_owners();
--   ALTER TABLE sortyard.event DROP COLUMN IF EXISTS credential_owners;
--   DELETE FROM sortyard.schema_migration WHERE version = '0051_event_credential_owner';
--   COMMIT;
ALTER TABLE sortyard.event ADD COLUMN credential_owners jsonb NOT NULL DEFAULT '{}'::jsonb;

CREATE FUNCTION sortyard.event_credential_owners() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    found text;
    owners text[];
    recorded jsonb := '{}'::jsonb;
BEGIN
    FOR found IN
        SELECT DISTINCT btrim(m[1], '''')
        FROM regexp_matches(
            NEW.doc::text, '(''?\y(?:[a-z]+/[a-z0-9-]+/)?p-[0-9a-f]{8}-[a-z0-9-]*''?)', 'g'
        ) AS m
    LOOP
        SELECT array_agg(DISTINCT c.owner_id) INTO owners
        FROM sortyard.model_credential AS c
        WHERE c.scope = 'personal'
          AND c.workspace_id = NEW.doc ->> 'workspace_id'
          AND c.owner_id IS NOT NULL
          AND CASE WHEN strpos(found, '/') > 0 THEN c.id = found
                   ELSE substring(c.id from '[^/]*$') = found END;
        IF cardinality(owners) = 1 THEN
            recorded := recorded || jsonb_build_object(found, owners[1]);
        END IF;
    END LOOP;
    NEW.credential_owners := recorded;
    RETURN NEW;
END
$$;
CREATE TRIGGER event_credential_owners BEFORE INSERT ON sortyard.event
    FOR EACH ROW EXECUTE FUNCTION sortyard.event_credential_owners();
