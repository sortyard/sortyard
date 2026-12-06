-- 0021 — each recorded transition is exported once (sy-observability-export).
--
-- The kernel service counts a transition (its count, its time in state and its span) when the
-- ledger holds its run row. It claims the transition here, in the transaction that reads the
-- row: the highest sequence of each item already counted. An item's transitions are recorded in
-- order (one is recorded only after the one before it), so a retried record step (a withdrawal
-- whose Job cleanup failed after it committed), overlapping attempts at one sequence, and a
-- restarted kernel find it claimed and count nothing more.
CREATE TABLE sortyard.transition_counted (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    sequence integer NOT NULL,
    PRIMARY KEY (workspace_id, item_id)
);

-- The transitions recorded before this table are not owed: each item's highest is taken as
-- counted. The kernel counts any transition above an item's row (or of an item with none) that
-- the ledger holds, at its sweep: a count that failed is owed durably, across a restart.
INSERT INTO sortyard.transition_counted (workspace_id, item_id, sequence)
SELECT workspace_id, item_id, max(sequence) FROM sortyard.item_run GROUP BY workspace_id, item_id;

-- Each worker Job seen to end is counted once (its outcome and reason): the kernel claims its
-- name here before counting it, so a Job still visible to a restarted kernel's look, sweep or
-- cleanup is not counted again. A claim is kept 30 days (a Job's name is never reused), and
-- pruned by the claims that follow.
CREATE TABLE sortyard.job_counted (
    workspace_id text NOT NULL,
    job_name text NOT NULL,
    counted_at timestamptz NOT NULL DEFAULT now(),
    -- A Job a cleanup lists ended is written here owed (counted false) before it is deleted,
    -- with what its count needs (its item, the state of the stay, how it ended): a kernel that
    -- stops before counting it leaves it owed, and the next kernel's sweep counts it.
    item_id text,
    stay_state text,
    phase text,
    reason text,
    counted boolean NOT NULL DEFAULT true,
    PRIMARY KEY (workspace_id, job_name)
);
CREATE INDEX job_counted_at ON sortyard.job_counted (counted_at);
CREATE INDEX job_counted_owed ON sortyard.job_counted (counted_at) WHERE NOT counted;
