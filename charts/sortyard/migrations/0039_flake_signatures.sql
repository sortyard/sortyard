-- 0039 — the known-flake signature registry as a registry definition (design of record
-- docs/decisions/concierge-routine-stops.md, build step 1; DECISIONS.md SY-DEC-040).
--
-- A workspace or project adopts known-flake signatures ([[signature]] entries of a test id, a
-- pattern over a check's output and its evidence) as a definition of kind flake-signatures,
-- versioned in sortyard.workflow like the state table (0020). It is never pinned at admission:
-- a signature adopted later applies to items admitted earlier. This widens 0023's check to the
-- new kind; ids are <kind>/workspace/<id> and <kind>/project/<id> as before.
ALTER TABLE sortyard.workflow
    DROP CONSTRAINT workflow_registry_document,
    ADD CONSTRAINT workflow_registry_document CHECK (
        (doc ->> 'kind' IN ('state-table', 'decision-policy', 'dependency-set', 'flake-signatures')
         AND doc ->> 'version' ~ '^[1-9][0-9]{0,8}$'
         AND id = (doc ->> 'kind') || CASE WHEN doc ? 'project_id'
             THEN '/project/' || (doc ->> 'project_id')
             ELSE '/workspace/' || workspace_id END) IS TRUE
    );
