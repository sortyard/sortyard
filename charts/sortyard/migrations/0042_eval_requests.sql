-- 0042 — held eval run requests (sy-eval-runner-v2; roadmap component 16).
--
-- createEvalRun answers 202 with the run's id and holds the request here until the Eval Runner
-- (sortyard.services.eval_runner) records the run: it takes held requests one at a time, oldest
-- first, and in one transaction writes the sortyard.eval_run row, its eval-verdict ledger Event
-- and deletes the request. The eval version is the one current when the run was requested.
CREATE TABLE sortyard.eval_request (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    -- The id the EvalRun will have (sortyard.eval_run.id is unique across workspaces).
    id text NOT NULL PRIMARY KEY,
    eval_id text NOT NULL,
    eval_version text NOT NULL,
    subject_ref text NOT NULL,
    requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    -- Admission order: the tie-break between requests made in the same instant.
    position bigint GENERATED ALWAYS AS IDENTITY,
    FOREIGN KEY (eval_id, eval_version) REFERENCES sortyard.eval (id, version)
);
CREATE INDEX ON sortyard.eval_request (requested_at, position);
