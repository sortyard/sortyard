-- 0054 — a worker Job's log bytes provably gone at the source (R4's exception, sy-r4-source-gap-release).
--
-- R4 keeps a Job until its final results, its log among them, are collected. A container whose
-- log no read can answer any more is released only on proof that its bytes are gone at the source:
-- a fresh read answers that the log no longer exists (the container removed, its logs
-- unretrievable), or its terminated state shows it was killed (OOMKilled, or a signal exit with a
-- kill reason) before its end; and every byte still readable is already in the kept log. Each such
-- container is recorded here, one row per Job, pod and container, before the Job may be deleted:
-- the reason, the evidence read and when. It is apart from the cap's flag (job_log.truncated),
-- which says lines were cut by design, and it is kept after the Job is gone (the item's evidence).
--
-- Reverses with (the schema and its migration record in one transaction, so a later migrate.sh
-- applies 0054 again rather than skipping it):
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.job_review_disposition;
--   DROP TABLE IF EXISTS sortyard.job_source_gap;
--   DELETE FROM sortyard.schema_migration WHERE version = '0054_job_source_gap';
--   COMMIT;
CREATE TABLE sortyard.job_source_gap (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    dispatch integer NOT NULL,
    job text NOT NULL,
    pod_uid text NOT NULL,
    container text NOT NULL,
    reason text NOT NULL CHECK (reason IN ('source-gone', 'killed')),
    evidence text NOT NULL,
    at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, dispatch, job, pod_uid, container),
    FOREIGN KEY (workspace_id, item_id, dispatch)
        REFERENCES sortyard.job_log (workspace_id, item_id, dispatch)
);

-- A killed or failed review Job whose result its stay's observation never answered (the stay
-- ended at its limit first) is answered by the sweep that releases it (R9): its result recovered
-- whole by the digest its message names (`recovered`, the findings kept here), or put to a person
-- (`result-unreadable`, an open ask until a person answers it). One row per Job, before the Job
-- may be deleted. Reversed with the table above: DROP TABLE IF EXISTS sortyard.job_review_disposition.
CREATE TABLE sortyard.job_review_disposition (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    dispatch integer NOT NULL,
    job text NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('recovered', 'result-unreadable')),
    detail jsonb NOT NULL,
    at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, dispatch, job)
);
