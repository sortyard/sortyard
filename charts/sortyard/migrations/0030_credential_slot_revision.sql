-- 0030 — one monotonic revision per credential slot (R3, sy-credential-precedence-followup-3;
-- src/sortyard/secrets/revision.py).
--
-- credential_slot: the write fence of each credential store slot (`<store kind>/<name>`). Every
-- write of a slot's value (a stored value, a sign-in's store, a refresh, a removal) is a
-- compare-and-set against `revision`, in the transaction that writes: the writer's revision
-- must be the row's, and the row's `workspace_id` (when set) the writer's workspace; the write
-- then moves `revision` up by one. A removal does the same and leaves the row as a tombstone
-- (`deleted`), so a revision is never reused or restored: the row is never deleted and its
-- revision never goes down. A sign-in is given the slot's revision once, when the kernel
-- service launches its Job (`sign_in_flow.revision`, a bump of its own), and never again.
CREATE TABLE sortyard.credential_slot (
    slot text PRIMARY KEY CHECK (slot ~ '^[a-z]+/[a-z]+/[a-z0-9][a-z0-9-]*$'),
    revision bigint NOT NULL CHECK (revision > 0),
    -- The workspace the slot is held by; null when nobody holds it (a tombstone).
    workspace_id text REFERENCES sortyard.workspace (id),
    deleted boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION sortyard.credential_slot_monotonic() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'credential_slot rows are never deleted (a removal is a tombstone)';
    END IF;
    IF NEW.slot <> OLD.slot OR NEW.revision <= OLD.revision THEN
        RAISE EXCEPTION 'credential_slot % revision must grow (% to %)',
            OLD.slot, OLD.revision, NEW.revision;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER credential_slot_monotonic BEFORE UPDATE OR DELETE ON sortyard.credential_slot
    FOR EACH ROW EXECUTE FUNCTION sortyard.credential_slot_monotonic();

-- The revision a sign-in flow was given, once, at its launch (Claude: by the kernel service
-- before it creates the Job; Codex: when the API starts the flow).
ALTER TABLE sortyard.sign_in_flow ADD COLUMN revision bigint;
