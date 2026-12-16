-- 0047 — connections: the first slice of the connector registry (sy-connector-registry,
-- ROADMAP-2026-12-11 'Connectors', SORTYARD-335).
--
-- One row per connection of a workspace, written through the API (putConnection,
-- deleteConnection; src/sortyard/api/connections.py). direction is in, out or tool as the
-- roadmap names them; the API accepts out only for now. connector is the name of an installed
-- adapter (for out, an entry point of SY-DEC-042's group sortyard.notify_channels). owner is the
-- actor of the principal that created it (SY-DEC-028), kept on later writes. A connection is
-- the workspace's (scope workspace, project_id NULL) or one project's (scope project).
-- settings is a flat object of string values, the adapter's non-secret settings; secrets is a
-- list of the names of the secrets the adapter reads, names only: no credential value is ever
-- stored here. revision is 1 for the first write and one more for each later one (a write
-- carries the revision it read). Nothing reads the rows yet.
--
-- Reverses with (the schema and its migration record in one transaction, so a later migrate.sh
-- applies 0047 again rather than skipping it):
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.connection;
--   DELETE FROM sortyard.schema_migration WHERE version = '0047_connection';
--   COMMIT;
CREATE TABLE sortyard.connection (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    id text NOT NULL CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'),
    direction text NOT NULL CHECK (direction IN ('in', 'out', 'tool')),
    connector text NOT NULL CHECK (connector <> ''),
    -- The actor that created it, as the audit log records actors.
    owner jsonb NOT NULL CHECK (jsonb_typeof(owner) = 'object'),
    scope text NOT NULL CHECK (scope IN ('workspace', 'project')),
    project_id text,
    CHECK ((scope = 'workspace' AND project_id IS NULL)
        OR (scope = 'project' AND project_id IS NOT NULL AND project_id <> '')),
    settings jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(settings) = 'object'),
    secrets jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(secrets) = 'array'),
    enabled boolean NOT NULL DEFAULT true,
    revision integer NOT NULL CHECK (revision >= 1),
    updated_by jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, id)
);
CREATE INDEX connection_project ON sortyard.connection (workspace_id, project_id);
