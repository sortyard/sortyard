-- 0057 — the flake registry (sy-flake-two-strikes-v2; lead decision 2026-12-21).
--
-- A test is registered by its exact test id, per project and repository: no pattern, no regex.
-- A red check whose failing test ids are all registered is re-run once automatically and each
-- of those tests takes a strike (`strikes`), once per failed run (`struck_runs`, the failed runs'
-- ids, so the same red seen twice strikes once). At the second strike the test is quarantined
-- (`quarantined_at`) and one fix ticket is filed through the ordinary backlog filing with an
-- ordinary generated id; `ticket` holds it, which makes filing idempotent: a row with a ticket
-- files nothing more. Strike and quarantine are written in one transaction on the row; filing
-- runs after that commit, setting `ticket` in the transaction that creates the entry, and is
-- retried on the next pass when it failed.
CREATE TABLE sortyard.flake_registry (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repository text NOT NULL,
    test_id text NOT NULL CHECK (test_id <> ''),
    strikes integer NOT NULL DEFAULT 0 CHECK (strikes >= 0),
    struck_runs text[] NOT NULL DEFAULT '{}',
    quarantined_at timestamptz,
    ticket text,
    registered_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, project_id, repository, test_id)
);
