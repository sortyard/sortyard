-- 0007 — saved console views (owner intent I96: Sortyard ships its dashboard).
--
-- A view is an A2UI v1.0 surface the console renders at a route, with the API reads that fill
-- its data model. Its spec is {route, a2ui, bindings}; src/sortyard/console/views.py checks it
-- (the a2ui messages against A2UI's v1.0 message schema and Sortyard's catalog, every binding a
-- GET operation a viewer may call, with only that operation's parameters) before it is stored.
-- The views Sortyard ships are packaged files (src/sortyard/console/views/*.json), not rows.
--
-- console_view holds each view as it is now; console_view_version is its history, one row per
-- version written, and only grows: UPDATE, DELETE and TRUNCATE are refused.
-- The tenant identifier is workspace_id, as on every table since 0001.
CREATE TABLE sortyard.console_view (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    id text NOT NULL CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    title text NOT NULL CHECK (title <> ''),
    -- The console route template the view answers, e.g. /board or /items/{item_id}; the same
    -- value as spec->>'route'.
    route text NOT NULL CHECK (route ~ '^/'),
    spec jsonb NOT NULL CHECK (jsonb_typeof(spec) = 'object'),
    -- IS TRUE: a spec with no route, or a JSON null one, makes the comparison NULL, which a
    -- bare CHECK would let through.
    CHECK ((jsonb_typeof(spec -> 'route') = 'string' AND spec ->> 'route' = route) IS TRUE),
    -- 1 for the first write, one more for each later one.
    version integer NOT NULL CHECK (version >= 1),
    -- The actor that first wrote it, as the audit log records actors.
    created_by jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, id)
);

CREATE TABLE sortyard.console_view_version (
    workspace_id text NOT NULL,
    view_id text NOT NULL,
    version integer NOT NULL CHECK (version >= 1),
    title text NOT NULL CHECK (title <> ''),
    route text NOT NULL CHECK (route ~ '^/'),
    spec jsonb NOT NULL CHECK (jsonb_typeof(spec) = 'object'),
    CHECK ((jsonb_typeof(spec -> 'route') = 'string' AND spec ->> 'route' = route) IS TRUE),
    -- The actor that wrote this version.
    written_by jsonb NOT NULL,
    written_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, view_id, version),
    FOREIGN KEY (workspace_id, view_id) REFERENCES sortyard.console_view (workspace_id, id)
);
CREATE TRIGGER append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON sortyard.console_view_version
    FOR EACH STATEMENT EXECUTE FUNCTION sortyard.refuse('is append-only');
