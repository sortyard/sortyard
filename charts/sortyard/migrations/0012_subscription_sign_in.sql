-- 0012 — subscription sign-in flows and what is known of each signed-in credential
-- (owner intents I96, I98, I106).
--
-- sign_in_flow: one row per sign-in started from the API (Codex by device code), so any API
-- replica can poll or cancel it. It holds what the provider gave to identify the pending grant
-- (device_auth_id, user_code), never a token; those two are cleared when the flow ends, and an
-- ended row is kept only as the answer to a later poll. At most one live flow per workspace,
-- provider and credential name.
--
-- credential_status: what the API learned when it wrote a credential by sign-in (who signed in,
-- when the access token expires), and what a keeper reports of its refreshes; never a token.
-- The credential itself lives in the credential store (src/sortyard/secrets), not here. A row
-- is keyed by the store's slot, <kind>/<name>.
CREATE TABLE sortyard.sign_in_flow (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    flow_id text NOT NULL,
    provider text NOT NULL CHECK (provider IN ('codex')),
    name text NOT NULL CHECK (name ~ '^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$'),
    state text NOT NULL CHECK (state IN ('pending', 'complete', 'failed', 'expired')),
    reason text,
    device_auth_id text,
    user_code text,
    interval_seconds integer NOT NULL DEFAULT 5,
    expires_at timestamptz NOT NULL,
    created_by jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    ended_at timestamptz,
    PRIMARY KEY (workspace_id, flow_id),
    CHECK ((state = 'pending') = (ended_at IS NULL)),
    CHECK (state = 'pending' OR (device_auth_id IS NULL AND user_code IS NULL))
);
CREATE UNIQUE INDEX sign_in_flow_one_live ON sortyard.sign_in_flow (workspace_id, provider, name)
    WHERE state = 'pending';

CREATE TABLE sortyard.credential_status (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    slot text NOT NULL,
    -- Who the provider says signed in (an e-mail address or account id), when it says so.
    signed_in_as text,
    -- ok: the last write or refresh succeeded; failed: a keeper's refresh failed (reason).
    outcome text NOT NULL CHECK (outcome IN ('ok', 'failed')),
    reason text,
    last_success timestamptz,
    access_expires_at timestamptz,
    updated_by jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, slot)
);
