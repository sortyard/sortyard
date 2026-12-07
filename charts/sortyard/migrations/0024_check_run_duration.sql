-- 0024 — how long a repository's checks take (sy-checking-limit-from-history, plan item C2).
--
-- The CI adapter keeps what each completed run of a head's wanted checks took, by repository
-- and check run id (a run seen again on a later look is kept once). At admission an item's
-- checking limit is worked out from its repository's latest runs: the longest, with a margin,
-- no shorter than the table's limit and no longer than its `running` ceiling, unless the lane
-- sets check-limit. sortyard.check_run_read (0016) holds only failed runs' reads, with no
-- duration, so the durations are kept here rather than read from GitHub at admission.
CREATE TABLE sortyard.check_run_duration (
    repository text NOT NULL,
    run_id bigint NOT NULL,
    name text NOT NULL,
    seconds double precision NOT NULL CHECK (seconds >= 0),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repository, run_id)
);
CREATE INDEX check_run_duration_latest
    ON sortyard.check_run_duration (repository, name, recorded_at DESC);
