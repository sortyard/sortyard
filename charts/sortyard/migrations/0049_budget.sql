-- 0049 — budgets: spend limits as records (sy-budget-api-v2, SY-DEC-029 (5).1, (5).6 and its
-- build entry 3; SORTYARD-308).
--
-- One row per budget of a workspace, written through the API (putBudget, deleteBudget;
-- src/sortyard/api/budgets.py). scope is workspace (scope_id the workspace's id) or project
-- (scope_id the project's id); acting_identity is refused by the API until usage names acting
-- identities (sy-usage-identity). period is month: the calendar month in UTC, the only period.
-- The limit is either money (limit_amount, limit_currency: the list-price money equivalent,
-- SY-DEC-029 (2)) or tokens (limit_tokens: input + output, cache tokens not counted), never both.
-- limit_revision is 1 for the first write and one more for every write that changes the limit.
-- The record carries no spend: src/sortyard/budgets.py computes it from the stays' usage.
--
-- Reverses with (the schema and its migration record in one transaction, so a later migrate.sh
-- applies 0049 again rather than skipping it):
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.budget;
--   DELETE FROM sortyard.schema_migration WHERE version = '0049_budget';
--   COMMIT;
CREATE TABLE sortyard.budget (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    id text NOT NULL CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'),
    scope text NOT NULL CHECK (scope IN ('workspace', 'project')),
    scope_id text NOT NULL CHECK (scope_id <> ''),
    period text NOT NULL CHECK (period = 'month'),
    limit_amount numeric CHECK (limit_amount > 0),
    limit_currency text CHECK (limit_currency ~ '^[A-Z]{3}$'),
    limit_tokens bigint CHECK (limit_tokens > 0),
    CHECK ((limit_amount IS NOT NULL AND limit_currency IS NOT NULL AND limit_tokens IS NULL)
        OR (limit_amount IS NULL AND limit_currency IS NULL AND limit_tokens IS NOT NULL)),
    limit_revision integer NOT NULL CHECK (limit_revision >= 1),
    updated_by jsonb NOT NULL CHECK (jsonb_typeof(updated_by) = 'object'),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, id)
);
CREATE INDEX budget_scope ON sortyard.budget (workspace_id, scope, scope_id);
