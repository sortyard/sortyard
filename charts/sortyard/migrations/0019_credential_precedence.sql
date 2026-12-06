-- 0019 — workspace-shared and personal model credentials, the credential settings per stage and
-- per item, and the binding of each stage run (SY-DEC-028 (3); build entry 4,
-- sy-credential-precedence; src/sortyard/credential_precedence.py).
--
-- model_credential: the registry of the credentials a run may resolve to, never a value (the
-- value is in the credential store, at `slot`). A credential is workspace-shared (owner_id
-- null) or personal to one principal of the workspace. Its provider is the provider a stage
-- runs on (provider_config.provider) and its kind is `subscription` (byos) or `key` (byok); the
-- store kind follows from the two. A removed credential's row is deleted: a pin naming it is
-- then `pin_missing`. A revoked one (its owner removed from the workspace) is kept, so a pin
-- naming it says `pin_revoked`.
CREATE TABLE sortyard.model_credential (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    scope text NOT NULL CHECK (scope IN ('workspace', 'personal')),
    owner_id text REFERENCES sortyard.principal (id),
    CHECK ((scope = 'personal') = (owner_id IS NOT NULL)),
    provider text NOT NULL CHECK (provider IN ('claude', 'codex')),
    kind text NOT NULL CHECK (kind IN ('subscription', 'key')),
    name text NOT NULL CHECK (name ~ '^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$'),
    -- The credential store slot that holds the value: `<store kind>/<store name>`.
    slot text NOT NULL UNIQUE,
    expires_at timestamptz,
    revoked_at timestamptz,
    -- Registered before its value is written (a personal credential being added): its slot is
    -- personal from then on, so no value stored there is taken for a shared one; not usable.
    pending boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX model_credential_name ON sortyard.model_credential
    (workspace_id, COALESCE(owner_id, ''), provider, kind, name);

-- credential_pin and credential_kind, beside the provider configuration: per stage of a
-- workspace (target 'stage', key the stage) and per item (target 'item', key the item id).
-- Both nullable: unset is distinct from an explicit `prefer_subscription`. A pin is not a
-- foreign key: a pin whose credential is gone stays, and resolves to `pin_missing`.
CREATE TABLE sortyard.credential_setting (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    target text NOT NULL CHECK (target IN ('stage', 'item')),
    key text NOT NULL CHECK (key <> ''),
    CHECK (target <> 'stage' OR key IN ('build', 'fix', 'review', 'view')),
    credential_pin text CHECK (credential_pin <> ''),
    credential_kind text CHECK (credential_kind IN ('subscription', 'key', 'prefer_subscription')),
    updated_by jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, target, key)
);

-- run_binding: each stage run, bound once when it is created to (acting identity or none,
-- principal) by the authorized action that made it (start, fix, retry, review_start), or
-- inheriting the whole stored binding of the run it follows (an automatic transition:
-- `inherited_from`). The binding is resolved, not enforced (enforcement is build entry 7).
-- The resolution is recorded on the run: the credential's id and scope (never its value), the
-- step of the order that decided, and the reason when none was usable.
CREATE TABLE sortyard.run_binding (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    item_id text NOT NULL,
    stage text NOT NULL CHECK (stage IN ('build', 'fix', 'review', 'view')),
    principal_id text NOT NULL REFERENCES sortyard.principal (id),
    acting_identity_id text REFERENCES sortyard.acting_identity (id),
    bound_by text NOT NULL CHECK (bound_by IN ('start', 'fix', 'retry', 'review_start', 'inherit')),
    inherited_from text REFERENCES sortyard.run_binding (id),
    CHECK ((bound_by = 'inherit') = (inherited_from IS NOT NULL)),
    created_at timestamptz NOT NULL DEFAULT now(),
    provider text CHECK (provider IN ('claude', 'codex')),
    credential_id text,
    credential_scope text CHECK (credential_scope IN ('workspace', 'personal')),
    CHECK ((credential_id IS NULL) = (credential_scope IS NULL)),
    credential_step text
        CHECK (credential_step IN ('stage_pin', 'item_pin', 'personal', 'workspace', 'none')),
    credential_reason text,
    resolved_at timestamptz
);
CREATE INDEX run_binding_item ON sortyard.run_binding (workspace_id, item_id);
