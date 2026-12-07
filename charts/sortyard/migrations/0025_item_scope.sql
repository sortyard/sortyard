-- 0025 — an item's scope is recorded at admission (plan item X1, P10; sy-scope-input).
--
-- The repositories, and optionally the paths, an item may change: what admission was given,
-- else the item's own repository ({"repositories": [<repository>]}). An amendment changes it as
-- an input version (sortyard.item_input.scope, migration 0022); this is version 1's. Null for an
-- item admitted before this migration: its scope is its repository.
ALTER TABLE sortyard.item_spec
    ADD COLUMN scope jsonb CHECK (scope IS NULL OR jsonb_typeof(scope) = 'object');
