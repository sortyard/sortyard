-- 0052 — what the kernel collected of each view agent Job before deleting it (R4;
-- sy-kernel-view-agent-v2, src/sortyard/services/view_agent.py).
--
-- One row per pod of a view Job, written before the Job is deleted: its containers' logs and
-- termination messages as read (`log`, `messages`), or, for a pod that never started (the one
-- exception R4 allows), `unstarted` with nothing collected. Each container's log is kept up to
-- LOG_CAP (2 MiB, the cap a dispatch's log has; sortyard.kernel.store): a longer one keeps its
-- whole lines within the cap and ends in the LOG_TRUNCATED marker line, and `truncated` is set
-- (what came after is not kept by design). A Job whose pods were all gone
-- before collection (it never had one that started) leaves one row with pod '' and unstarted.
-- workspace_id and request_id are the Job's own labels/annotations (no foreign key: the
-- evidence outlives what it is about).
--
-- `console_view_log` is each container's log as read so far, while its Job runs (R4: read on
-- from its cursor, the time and count of the last line kept, as a dispatch's log is, so the
-- head is kept before the kubelet rotates it away), masked as kept (sortyard.redaction), up to
-- LOG_CAP then the LOG_TRUNCATED marker (`capped`, `dropped` counting the bytes not kept).
-- `truncated` is set when the log was cut or its first read did not begin with the start
-- marker line the kernel prints first (its head was rotated away before it was read).
--
-- Reverses with:
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.console_view_log;
--   DROP TABLE IF EXISTS sortyard.console_view_job;
--   DELETE FROM sortyard.schema_migration WHERE version = '0052_console_view_job';
--   COMMIT;
CREATE TABLE sortyard.console_view_job (
    job text NOT NULL,
    job_uid text NOT NULL,
    pod text NOT NULL,
    workspace_id text,
    request_id text NOT NULL,
    unstarted boolean NOT NULL,
    truncated boolean NOT NULL DEFAULT false,
    log jsonb NOT NULL CHECK (jsonb_typeof(log) = 'object'),
    messages jsonb NOT NULL CHECK (jsonb_typeof(messages) = 'object'),
    collected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (job_uid, pod)
);
CREATE INDEX console_view_job_request ON sortyard.console_view_job (workspace_id, request_id);

CREATE TABLE sortyard.console_view_log (
    job_uid text NOT NULL,
    pod text NOT NULL,
    container text NOT NULL,
    cursor_at timestamptz,
    cursor_seen integer NOT NULL DEFAULT 0,
    log text NOT NULL DEFAULT '',
    capped boolean NOT NULL DEFAULT false,
    truncated boolean NOT NULL DEFAULT false,
    dropped bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (job_uid, pod, container)
);
