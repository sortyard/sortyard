-- 0041 — the layer stack as a registry definition (sy-layered-persistence; the design of record
-- docs/decisions/layered-persistence.md, build step 1).
--
-- The ordered layers a Job's context is composed from (org, project-agent, job-class,
-- workflow-phase, item, repo, scratch) and which of them the agent may write are adopted per
-- workspace or project as a definition of kind layer-stack, versioned in sortyard.workflow like
-- the state table (0020) and pinned at admission in item_spec.definitions / item_pin.definitions
-- (0021) under the key "layer-stack". Until one is adopted the image's stack applies. This
-- widens 0040's check to the new kind, exactly as 0023 did; the version and id rules are
-- unchanged, and an unknown kind is still refused.
ALTER TABLE sortyard.workflow
    DROP CONSTRAINT workflow_registry_document,
    ADD CONSTRAINT workflow_registry_document CHECK (
        (doc ->> 'kind' IN ('state-table', 'decision-policy', 'dependency-set', 'flake-signatures',
                             'environment', 'layer-stack')
         AND doc ->> 'version' ~ '^[1-9][0-9]{0,8}$'
         AND id = (doc ->> 'kind') || CASE WHEN doc ? 'project_id'
             THEN '/project/' || (doc ->> 'project_id')
             ELSE '/workspace/' || workspace_id END) IS TRUE
    );
