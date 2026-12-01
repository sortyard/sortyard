-- 0009 — which provider, model and effort each kind of work runs on (SY-API-PROVIDER-CONFIG).
--
-- One row per workspace and stage, written only by updateProviderConfig (role admin) and
-- recorded in the audit log. A stage with no row runs on its policy default, which the API
-- reports with source `default` (src/sortyard/api/handlers.py).
CREATE TABLE sortyard.provider_config (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    stage text NOT NULL CHECK (stage IN ('build', 'fix', 'review', 'view')),
    provider text NOT NULL CHECK (provider IN ('claude', 'codex')),
    model text NOT NULL CHECK (model <> ''),
    effort text CHECK (effort IN ('low', 'medium', 'high')),
    updated_by jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, stage)
);
