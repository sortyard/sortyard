-- 0009 — which provider, model and effort each kind of work runs on (owner intent I96).
--
-- One row per workspace and stage, written by the API's updateProviderConfig (admin only) and
-- recorded in the audit log and the ledger. A stage with no row runs on the policy default,
-- which the API holds (src/sortyard/api/handlers.py). Worker Jobs do not read this table yet;
-- until sy-kernel-provider-argv does, the API reports every stage as not applied.
-- The tenant identifier is workspace_id, as on every table since 0001.
CREATE TABLE sortyard.provider_config (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    stage text NOT NULL CHECK (stage IN ('build', 'fix', 'review', 'view')),
    provider text NOT NULL CHECK (provider IN ('claude', 'codex')),
    model text NOT NULL CHECK (model ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$'),
    effort text CHECK (effort IN ('low', 'medium', 'high')),
    -- The actor that wrote it, as the audit log records actors.
    updated_by jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, stage)
);
