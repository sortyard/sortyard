-- 0049 — notification addresses: bindings, preferences, bind notifications and their
-- deliveries (sy-notify-addresses-api-v2; SY-DEC-042 Build entry 2; src/sortyard/api/notify.py).
--
-- notify_binding: a principal's address on one channel. state pending (started, unproven),
-- proven (the address answered its bind notification), live (accepted), failing (a permanent
-- delivery failure on a live binding; never revoked by it), revoked. An address held by a
-- binding that is not revoked is unique per (channel, address) across the installation. A
-- telegram binding has no address until its confirm reports the vendor's numeric id.
-- material holds what the channel needs beyond the address (webpush: p256dh, auth).
--
-- notify_preference: the channels a principal chooses per event kind; no row is no channel.
--
-- notification: a notification (id: 128 random bits). This slice writes kind bind only; the
-- stored result of each interaction answered is kept under its interaction key.
--
-- notify_delivery: one send (or edit) of a notification, claimed by the notifier under a
-- lease. notify_delivery_attempt: one row per claim, appended once and closed once (the
-- trigger below refuses any other change, and any delete).
--
-- The api_token role check admits the notifier machine role.
--
-- Reverses with (the schema and its migration record in one transaction):
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.notify_delivery_attempt, sortyard.notify_delivery,
--       sortyard.notification, sortyard.notify_preference, sortyard.notify_binding;
--   DROP FUNCTION IF EXISTS sortyard.notify_attempt_closed_once();
--   DELETE FROM sortyard.api_token WHERE role = 'notifier';
--   ALTER TABLE sortyard.api_token DROP CONSTRAINT api_token_role_check;
--   ALTER TABLE sortyard.api_token ADD CONSTRAINT api_token_role_check CHECK (role IN (
--       'admin', 'operator', 'viewer', 'filer', 'conductor', 'build-worker', 'sensor',
--       'grooming-agent'));
--   DELETE FROM sortyard.schema_migration WHERE version = '0049_notify_addresses';
--   COMMIT;
ALTER TABLE sortyard.api_token DROP CONSTRAINT api_token_role_check;
ALTER TABLE sortyard.api_token ADD CONSTRAINT api_token_role_check CHECK (role IN (
    'admin', 'operator', 'viewer', 'filer', 'conductor', 'build-worker', 'sensor',
    'grooming-agent', 'notifier'
));

CREATE TABLE sortyard.notify_binding (
    id text PRIMARY KEY,
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    principal_id text NOT NULL REFERENCES sortyard.principal (id),
    channel text NOT NULL CHECK (channel <> ''),
    address text CHECK (address <> ''),
    material jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(material) = 'object'),
    state text NOT NULL
        CHECK (state IN ('pending', 'proven', 'live', 'failing', 'revoked')),
    vendor_name text,
    acting_identity_id text REFERENCES sortyard.acting_identity (id),
    started_at timestamptz NOT NULL DEFAULT now(),
    proven_at timestamptz,
    accepted_at timestamptz,
    revoked_at timestamptz,
    CHECK ((state = 'revoked') = (revoked_at IS NOT NULL)),
    CHECK (address IS NOT NULL OR state = 'pending' OR state = 'revoked')
);
CREATE UNIQUE INDEX notify_binding_address ON sortyard.notify_binding (channel, address)
    WHERE state <> 'revoked' AND address IS NOT NULL;
CREATE INDEX notify_binding_principal ON sortyard.notify_binding (workspace_id, principal_id);

CREATE TABLE sortyard.notify_preference (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    principal_id text NOT NULL REFERENCES sortyard.principal (id),
    event_kind text NOT NULL CHECK (event_kind IN ('escalation', 'decision')),
    channels text[] NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, principal_id, event_kind)
);

CREATE TABLE sortyard.notification (
    id text PRIMARY KEY CHECK (id ~ '^[0-9a-f]{32}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    kind text NOT NULL CHECK (kind IN ('bind', 'item')),
    binding_id text REFERENCES sortyard.notify_binding (id),
    CHECK (kind <> 'bind' OR binding_id IS NOT NULL),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    results jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(results) = 'object')
);
CREATE INDEX notification_binding ON sortyard.notification (binding_id);

CREATE TABLE sortyard.notify_delivery (
    id text PRIMARY KEY,
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    notification_id text NOT NULL REFERENCES sortyard.notification (id),
    kind text NOT NULL CHECK (kind IN ('send', 'edit')),
    state text NOT NULL
        CHECK (state IN ('pending', 'claimed', 'sent', 'failed', 'expired', 'ineligible')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error text,
    sent_at timestamptz,
    lease_id text,
    lease_until timestamptz,
    delivery_ref text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((state = 'claimed') = (lease_id IS NOT NULL AND lease_until IS NOT NULL))
);
CREATE INDEX notify_delivery_state ON sortyard.notify_delivery (workspace_id, state, created_at);

CREATE TABLE sortyard.notify_delivery_attempt (
    delivery_id text NOT NULL REFERENCES sortyard.notify_delivery (id),
    attempt integer NOT NULL CHECK (attempt >= 1),
    lease_id text NOT NULL,
    claimed_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    outcome text CHECK (outcome IN ('sent', 'retryable', 'permanent', 'lease_lapsed')),
    error text,
    CHECK ((finished_at IS NULL) = (outcome IS NULL)),
    PRIMARY KEY (delivery_id, attempt)
);

-- An attempt is appended once and closed once: an update only closes an open attempt and
-- changes nothing else; no attempt is deleted.
CREATE FUNCTION sortyard.notify_attempt_closed_once() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'a delivery attempt is never deleted';
    END IF;
    IF OLD.finished_at IS NOT NULL OR NEW.finished_at IS NULL
        OR NEW.delivery_id <> OLD.delivery_id OR NEW.attempt <> OLD.attempt
        OR NEW.lease_id <> OLD.lease_id OR NEW.claimed_at <> OLD.claimed_at THEN
        RAISE EXCEPTION 'a delivery attempt is closed once and otherwise never changed';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER notify_attempt_closed_once
    BEFORE UPDATE OR DELETE ON sortyard.notify_delivery_attempt
    FOR EACH ROW EXECUTE FUNCTION sortyard.notify_attempt_closed_once();
