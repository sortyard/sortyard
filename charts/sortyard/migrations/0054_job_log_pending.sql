-- 0054 — bytes a log collector read are durable before anything depends on them
-- (sy-joblog-fresh-read-durable, R4).
--
-- Before the collector keeps what it read of a container (sortyard.job_log_line, its cursor
-- moved in the same transaction), it writes the read here, masked as it will be kept, in a
-- transaction of its own. The keep deletes every pending read of the container its new cursor
-- reaches. A keep that fails (its connection lost, its cursor moved by another collector, its
-- log sealed by an older one) leaves the read here: the next attempt keeps, from the cursor
-- as it then is, each line past it, whether or not the pod can still be read.
--
-- One row per read: the cursor it was read from (`was_at`, `was_seen`; NULL: from the start)
-- and the cursor after its last line (`to_at`, `to_seen`), and its lines as a JSON array of
-- [time printed, cursor time, cursor count, text, held]: each line's own cursor, so a retry
-- against a cursor that moved keeps exactly the lines after it, and a keep never moves a
-- cursor past a pending line it did not keep. `held`: a line the read held back (one not
-- ended yet, a credential's start), kept only once its source can give no more. A log cut at
-- its cap keeps its cursor at its last line kept; what was read past it stays here.
--
-- While a dispatch has a pending read, its log does not end (whole or incomplete), is not
-- proof that a Job was collected, and no gap may be recorded for it. A pending read on a log
-- an older collector sealed reopens it (complete_at NULL, incomplete true): it reads as
-- incomplete until the cursor reaches the read's end.
CREATE TABLE sortyard.job_log_pending (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    dispatch integer NOT NULL,
    job text NOT NULL,
    container text NOT NULL,
    to_at timestamptz NOT NULL,
    to_seen integer NOT NULL CHECK (to_seen >= 1),
    was_at timestamptz,
    was_seen integer,
    lines jsonb NOT NULL,
    read_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, dispatch, job, container, to_at, to_seen),
    FOREIGN KEY (workspace_id, item_id, dispatch)
        REFERENCES sortyard.job_log (workspace_id, item_id, dispatch)
);
