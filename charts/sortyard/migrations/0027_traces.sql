-- 0027: what each item's trace is built from (owner intent I123, the traces addendum).
--
-- The kernel sends one trace per item to an OTLP collector, once the item has ended, from what
-- it recorded (sortyard.lane.traces): the stays are its run rows and their Events; the worker
-- Jobs are recorded here, because a Job (a failover's too) is deleted long before the item ends.
--
-- sortyard.trace_job is one row per Job attempt of a dispatch (attempt 0 the first, n its n-th
-- failover `<job>-fN`): written when the launcher creates the Job (`facts`: the mode and the
-- harness it runs with: provider, model, effort, limit and agent seconds) and once when the
-- observer first sees it ended (`outcome`: the worker's outcome, `timed-out`, `failed` or
-- `capacity`; `result`: the finding counts read off the worker's own result and the numbers of
-- its `stats`). Names and numbers only: never text a Job printed or reported.
--
-- sortyard.trace_sent is one row per item whose trace was handed to the exporter; an item's
-- trace is sent once.
--
-- sortyard.job_log.trace_id is the item's trace id on each dispatch's log, so a log whose pod
-- was gone before its first line was read still names its trace.
CREATE TABLE sortyard.trace_job (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    dispatch integer NOT NULL,
    attempt integer NOT NULL CHECK (attempt >= 0),
    job text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    facts jsonb NOT NULL DEFAULT '{}'::jsonb,
    ended_at timestamptz,
    outcome text,
    result jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (workspace_id, item_id, dispatch, attempt),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);

CREATE TABLE sortyard.trace_sent (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    sent_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);

ALTER TABLE sortyard.job_log ADD COLUMN trace_id text;
