-- 0032 — one monotonic revision per credential slot, and the slot's value by pointer (R3,
-- runner doctrine; sy-credential-precedence-followup-3; src/sortyard/secrets/revision.py).
--
-- credential_slot: each credential store slot (`<store kind>/<name>`). Every write of a slot (a
-- stored value, a sign-in's store, a refresh, a removal) is one compare-and-set against
-- `revision`, in the one transaction that writes: the writer's revision must be the row's, and
-- the row's `workspace_id` (when set) the writer's workspace; the write moves `revision` up by
-- one and `pointer` to the value it brings. A value lives outside the database (a Kubernetes
-- Secret of its own, `credential_value`), written before the compare-and-set and never
-- modified, so the value and its revision take effect together, in this row, or not at all.
-- A removal bumps the revision, clears the pointer and leaves the row as a tombstone
-- (`deleted`): the row is never deleted and its revision never goes down (a trigger refuses
-- both), so no revision is ever reused or restored.
CREATE TABLE sortyard.credential_slot (
    slot text PRIMARY KEY CHECK (slot ~ '^[a-z]+/[a-z]+/[a-z0-9][a-z0-9-]*$'),
    revision bigint NOT NULL CHECK (revision > 0),
    -- The workspace the slot is held by; null when nobody holds it (a tombstone, or a slot
    -- never written).
    workspace_id text REFERENCES sortyard.workspace (id),
    deleted boolean NOT NULL DEFAULT false,
    -- The value the slot holds now (`credential_value.ref`); null when it holds none.
    pointer text,
    CHECK (NOT (deleted AND pointer IS NOT NULL)),
    -- The writer that named itself on the write that set the pointer (a sign-in's flow id).
    writer text,
    -- A value stored before this migration, in the earlier release's shared Secret of its
    -- kind, not yet carried over to a value of its own (`revision.adopt`, kernel-side).
    legacy boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION sortyard.credential_slot_monotonic() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'credential_slot rows are never deleted (a removal is a tombstone)';
    END IF;
    -- Clearing the legacy mark alone (nothing was there to carry over) keeps the revision.
    IF NEW.slot = OLD.slot AND NEW.revision = OLD.revision
        AND NEW.workspace_id IS NOT DISTINCT FROM OLD.workspace_id
        AND NEW.deleted = OLD.deleted AND NEW.pointer IS NOT DISTINCT FROM OLD.pointer
        AND NEW.writer IS NOT DISTINCT FROM OLD.writer AND OLD.legacy AND NOT NEW.legacy THEN
        RETURN NEW;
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

-- credential_value: every value object a write made in the store, recorded (committed) before
-- the object is made, so none is ever lost track of. `state`: `pending` (made, or being made;
-- its compare-and-set not yet run), `live` (a slot points at it), `superseded` (a later write
-- or a removal moved the pointer off it), `refused` (its compare-and-set was refused),
-- `collecting` (the collector is deleting its object). The collector (`revision.collect`,
-- kernel-side) takes every value that has not been live for a while to `collecting`, deletes
-- its object, then the row. A compare-and-set points a slot only at a value still `pending`
-- (locked), so a value being collected is never made live. A Job is never given a pointed
-- value by reference (the launcher copies it into the Job's own Secret), so a superseded one
-- is read by nothing after that while.
CREATE TABLE sortyard.credential_value (
    ref text PRIMARY KEY CHECK (ref ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    slot text NOT NULL,
    state text NOT NULL CHECK (state IN ('pending', 'live', 'superseded', 'refused', 'collecting')),
    changed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX credential_value_gone ON sortyard.credential_value (changed_at)
    WHERE state <> 'live';

-- The revision a sign-in flow was given, once, at its launch (Claude: by the kernel service
-- before it creates the Job; Codex: when the API starts the flow).
ALTER TABLE sortyard.sign_in_flow ADD COLUMN revision bigint;

-- The revision a Claude sign-in's slot was at when its start was accepted (by the API, under
-- the slot's lock): the kernel service issues the flow its revision only while the slot is
-- still at this one, so a start accepted before a removal, a rotation or another workspace's
-- write never gets a revision after it. A flow started under an earlier release has none and
-- is never issued one: it is started again.
ALTER TABLE sortyard.sign_in_flow ADD COLUMN start_revision bigint;

-- Every slot the registry holds starts here held by the registry's workspace, its value still
-- in the earlier release's Secret (`legacy`): the kernel carries each over to a value of its
-- own by a compare-and-set like any write (`revision.adopt`). Until then it reads as not set.
INSERT INTO sortyard.credential_slot (slot, revision, workspace_id, deleted, legacy)
SELECT slot, 1, workspace_id, false, true FROM sortyard.model_credential
WHERE slot ~ '^[a-z]+/[a-z]+/[a-z0-9][a-z0-9-]*$'
ON CONFLICT (slot) DO NOTHING;
