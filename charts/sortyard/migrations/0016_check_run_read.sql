-- 0016 — a failed check run's job is read once (sy-fix-finding-failing-tests).
--
-- The CI adapter reads a failed check run's job (its steps and its log) for the finding a
-- fixer gets. What it made of them (the log's tail and the failure) is kept here by repository
-- and check run id, so a run seen again (a fix that changed nothing returns the item to
-- checking on the same head) is not read again, by this kernel or a restarted one.
CREATE TABLE sortyard.check_run_read (
    repository text NOT NULL,
    run_id bigint NOT NULL,
    tail text NOT NULL,
    failure jsonb NOT NULL,
    read_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repository, run_id)
);
