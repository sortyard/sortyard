-- 0020 — the definition registry on sortyard.workflow: state tables and decision policies as
-- versioned definitions (owner intent I112; DECISIONS.md SY-DEC-040, first slice entry 1,
-- sy-definitions-registry-store).
--
-- sortyard.workflow (0001) was the §3 Workflow definition store, keyed by (id, version), with
-- immutable rows; nothing ever wrote or read it, and its document was a pre-kernel stage list.
-- spec/workflow.schema.json now defines the document as one adopted version of the item state
-- table (kind state-table) or of the decision policy (kind decision-policy), in the scope of a
-- workspace or, with project_id, of one project; this migration adds what the registry reads
-- by, and makes the rows append-only (0001 refused UPDATE only).
--
-- Ids, so that (id, version) is unique across workspaces as 0001's key requires:
--   <kind>/workspace/<workspace id>   and   <kind>/project/<project id>
-- (project ids are unique across workspaces). version is "1", "2", ... per id; `number` is it as
-- an integer, for ordering. src/sortyard/definitions.py checks every document before it is
-- written: a definition that fails gets no row. With no row in any scope, the image's files
-- (src/sortyard/kernel/item_states.toml, decision_policy.toml) are the definition.
ALTER TABLE sortyard.workflow
    ADD COLUMN kind text GENERATED ALWAYS AS (doc ->> 'kind') STORED,
    ADD COLUMN project_id text GENERATED ALWAYS AS (doc ->> 'project_id') STORED,
    ADD COLUMN number integer GENERATED ALWAYS AS ((doc ->> 'version')::integer) STORED,
    ADD CONSTRAINT workflow_registry_document CHECK (
        (doc ->> 'kind' IN ('state-table', 'decision-policy')
         AND doc ->> 'version' ~ '^[1-9][0-9]{0,8}$'
         AND id = (doc ->> 'kind') || CASE WHEN doc ? 'project_id'
             THEN '/project/' || (doc ->> 'project_id')
             ELSE '/workspace/' || workspace_id END) IS TRUE
    );
CREATE INDEX ON sortyard.workflow (workspace_id, kind, project_id, number);
CREATE TRIGGER append_only BEFORE DELETE OR TRUNCATE ON sortyard.workflow
    FOR EACH STATEMENT EXECUTE FUNCTION sortyard.refuse('rows are immutable definition versions');
