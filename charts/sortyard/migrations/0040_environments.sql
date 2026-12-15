-- 0040 — the environment as a registry definition (docs/decisions/environments-per-job-class.md,
-- build step 1; SORTYARD-294, sy-environments-per-job-class).
--
-- A job's environment (its toolchain, the services it may reach, its network stance and its
-- sandbox profile) is adopted per workspace or project as a definition of kind environment,
-- versioned in sortyard.workflow like the state table (0020) and pinned at admission in
-- item_spec.definitions / item_pin.definitions (0021) under the key "environment". Until one is
-- adopted a scope resolves to the environment the image ships. This widens 0039's check to the
-- new kind, as 0023 did for dependency-set; ids are <kind>/workspace/<id> and
-- <kind>/project/<id> as before, and the version check is unchanged.
ALTER TABLE sortyard.workflow
    DROP CONSTRAINT workflow_registry_document,
    ADD CONSTRAINT workflow_registry_document CHECK (
        (doc ->> 'kind' IN ('state-table', 'decision-policy', 'dependency-set', 'flake-signatures',
                             'environment')
         AND doc ->> 'version' ~ '^[1-9][0-9]{0,8}$'
         AND id = (doc ->> 'kind') || CASE WHEN doc ? 'project_id'
             THEN '/project/' || (doc ->> 'project_id')
             ELSE '/workspace/' || workspace_id END) IS TRUE
    );
