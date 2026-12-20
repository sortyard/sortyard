-- 0055 — bytes a log collector read are durable before anything depends on them
-- (sy-joblog-fresh-read-durable, R4).
--
-- Before the collector keeps what it read of a container (sortyard.job_log_line, its cursor
-- moved in the same transaction), it writes the read here, masked as it will be kept, in a
-- transaction of its own. The keep lets go each pending line of the container a kept line has
-- the identity of (below). A keep that fails (its connection lost, its cursor moved by another
-- collector, its log sealed by an older one) leaves the read here: the next attempt keeps each
-- line of it no kept line has the identity of, whether or not the pod can still be read.
--
-- One row per read, never overwritten by another (a read of a rotated log can end at the same
-- cursor as one that holds its lost prefix): the cursor it was read from (`was_at`, `was_seen`;
-- NULL: from the start) and the cursor after its last line (`to_at`, `to_seen`), and its lines
-- as a JSON array of [time printed, cursor time, cursor count, text, held, first time, first
-- count]. A line's identity is its place in the container's log as read: the cursor after it
-- (its time and its sequence number among the lines printed at that time); a record masked as
-- one covers the places from its first line's (`first`) to its last's. A pending line is let
-- go only once a kept line (sortyard.job_log_line, `job`, `from_*`, `to_*`) has its identity,
-- never because a cursor, a range of times or a line's text reaches or matches it; a kept
-- line at its place whose text is another (a read of a rotated log numbers the lines at one
-- time from its own first) does not count. A keep that reaches only part of a read leaves the
-- rest in its row. `held`: a line the read held back (one not ended yet, a credential's
-- start), kept only once its source can give no more.
--
-- The cap (`LOG_CAP`) only stops new reads being stored: once a log is cut, a read is not
-- pended nor kept, but every read pending is still kept, past the cut.
--
-- While a dispatch has a pending read, its log does not end (whole or incomplete), is not
-- proof that a Job was collected, and no gap may be recorded for it. A pending read on a log
-- an older collector sealed reopens it (complete_at NULL, incomplete true): it reads as
-- incomplete until the cursor reaches the read's end.
CREATE TABLE sortyard.job_log_pending (
    id bigserial PRIMARY KEY,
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
    FOREIGN KEY (workspace_id, item_id, dispatch)
        REFERENCES sortyard.job_log (workspace_id, item_id, dispatch)
);
CREATE INDEX job_log_pending_container
    ON sortyard.job_log_pending (workspace_id, item_id, dispatch, job, container);
-- Each kept line's identity: the Job (pod) and the places in its container's log it covers.
-- NULL on a line the kernel writes itself and on one an older collector kept, whose place is
-- its sequence number among the container's lines at its time.
ALTER TABLE sortyard.job_log_line
    ADD COLUMN job text,
    ADD COLUMN from_at timestamptz,
    ADD COLUMN from_seen integer,
    ADD COLUMN to_at timestamptz,
    ADD COLUMN to_seen integer;
CREATE INDEX job_log_line_place
    ON sortyard.job_log_line (workspace_id, item_id, dispatch, job, container, to_at)
    WHERE job IS NOT NULL;
