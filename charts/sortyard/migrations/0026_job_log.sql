-- 0026 — a worker Job's log, kept after its pod is gone (owner intent I123, the job-log addendum).
--
-- One dispatch of an item (a build, a fix or a review) runs one worker Job, or a chain of them
-- when the dispatch fails over to another credential (`<job>-fN`). The kernel's log collector
-- (sortyard.lane.joblog), a loop of its own beside the observer, reads the log of each container
-- of those Jobs (clone, agent, push) and appends what is new here, masked once with the one
-- redaction (sortyard.redaction, S1): nothing unmasked is stored. getItemLog serves it;
-- `sortyard logs ITEM` reads it.
--
-- sortyard.job_log is one row per dispatch of a worker stay: how many lines and bytes it holds,
-- whether it was cut at the cap (one marker line is then its last), which of its Jobs were read
-- to the end after they ended (`drained`), and when it ended: `complete_at`, with `incomplete`
-- true when its Jobs or pods were gone before their last lines were read. Appending locks the row,
-- so two collectors never number a line twice.
--
-- sortyard.job_log_line holds the lines, numbered from 1 in the order kept, each with its
-- container and the time the container printed it. A line is a record: text a credential
-- spanned over several printed lines is masked and kept as one, newlines inside.
--
-- sortyard.job_log_cursor is, per Job and container, the last printed line kept: its time and how
-- many kept lines have that time. It is written in the same transaction as the lines, so a
-- collector that restarts reads on from it; lines it held back (a credential that may go on in
-- the next line) are read again from the pod.
CREATE TABLE sortyard.job_log (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    dispatch integer NOT NULL,
    lines integer NOT NULL DEFAULT 0 CHECK (lines >= 0),
    bytes bigint NOT NULL DEFAULT 0 CHECK (bytes >= 0),
    truncated boolean NOT NULL DEFAULT false,
    drained text[] NOT NULL DEFAULT '{}',
    complete_at timestamptz,
    incomplete boolean NOT NULL DEFAULT false,
    PRIMARY KEY (workspace_id, item_id, dispatch),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);
CREATE INDEX job_log_open ON sortyard.job_log (workspace_id, item_id) WHERE complete_at IS NULL;

CREATE TABLE sortyard.job_log_line (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    dispatch integer NOT NULL,
    seq integer NOT NULL CHECK (seq >= 1),
    container text NOT NULL,
    at timestamptz NOT NULL,
    text text NOT NULL,
    PRIMARY KEY (workspace_id, item_id, dispatch, seq),
    FOREIGN KEY (workspace_id, item_id, dispatch)
        REFERENCES sortyard.job_log (workspace_id, item_id, dispatch)
);

CREATE TABLE sortyard.job_log_cursor (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    dispatch integer NOT NULL,
    job text NOT NULL,
    container text NOT NULL,
    at timestamptz NOT NULL,
    seen integer NOT NULL CHECK (seen >= 1),
    PRIMARY KEY (workspace_id, item_id, dispatch, job, container),
    FOREIGN KEY (workspace_id, item_id, dispatch)
        REFERENCES sortyard.job_log (workspace_id, item_id, dispatch)
);
