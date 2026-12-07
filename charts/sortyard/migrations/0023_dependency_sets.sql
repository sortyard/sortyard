-- 0023 — the dependency set as a registry definition (plan item G1, owner intent I116;
-- DECISIONS.md SY-DEC-040, sy-dependency-set-kind).
--
-- What a lane capability file held of a lane's dependencies (its default needs, repositories,
-- secrets, services and check-limit) is adopted per workspace or project as a definition of kind
-- dependency-set, versioned in sortyard.workflow like the state table (0020) and pinned at
-- admission in item_spec.definitions / item_pin.definitions (0021) under the key
-- "dependency-set". Nothing else changes: until a set is adopted the lane file (the ConfigMap)
-- stays the item's dependency set, so the estate keeps working across the install. This widens
-- 0020's check to the new kind; ids are <kind>/workspace/<id> and <kind>/project/<id> as before.
ALTER TABLE sortyard.workflow
    DROP CONSTRAINT workflow_registry_document,
    ADD CONSTRAINT workflow_registry_document CHECK (
        (doc ->> 'kind' IN ('state-table', 'decision-policy', 'dependency-set')
         AND doc ->> 'version' ~ '^[1-9][0-9]{0,8}$'
         AND id = (doc ->> 'kind') || CASE WHEN doc ? 'project_id'
             THEN '/project/' || (doc ->> 'project_id')
             ELSE '/workspace/' || workspace_id END) IS TRUE
    );
