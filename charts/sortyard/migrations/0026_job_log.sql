-- 0026 — a worker Job's log, kept after its pod is gone (owner intent I123, the job-log addendum).
--
-- One dispatch of an item (a build, a fix or a review) runs one worker Job, or a chain of them
-- when the dispatch fails over to another credential. While the Job runs, and once more when it
-- ends, the kernel's observer reads the log of each of its containers (clone, agent, push) and
-- appends the new lines here, masked once with the one redaction (sortyard.redaction, S1):
-- nothing unmasked is stored. getItemLog serves it; `sortyard logs ITEM` reads it.
--
-- sortyard.job_log is one row per dispatch that has a log: how many lines and bytes it holds,
-- whether it was cut at the cap (one marker line is then its last), and when it was complete
-- (the Job ended and its last lines were read). Appending to a dispatch's log locks its row, so
-- two observers never number a line twice. sortyard.job_log_line holds the lines, numbered from 1
-- in the order they were kept, each with its container and the time the container printed it.
CREATE TABLE sortyard.job_log (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    dispatch integer NOT NULL,
    lines integer NOT NULL DEFAULT 0 CHECK (lines >= 0),
    bytes bigint NOT NULL DEFAULT 0 CHECK (bytes >= 0),
    truncated boolean NOT NULL DEFAULT false,
    complete_at timestamptz,
    PRIMARY KEY (workspace_id, item_id, dispatch),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);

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
CREATE INDEX job_log_line_container
    ON sortyard.job_log_line (workspace_id, item_id, dispatch, container, at DESC);
