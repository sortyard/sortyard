-- 0043 — the cancelled check runs the CI adapter asked GitHub to re-run (sy-hiccups-cancelled-rerun,
-- owner intent I128 and its addendum).
--
-- A cancelled run is not a result of the change: the CI adapter re-runs it rather than read it as
-- red, a run id at most once and a head (all its checks together) at most twice. Each re-run is
-- claimed here before it is asked (`POST .../actions/jobs/{id}/rerun`), by repository and run id,
-- in one transaction under the head's lock: two looks at once, a look after a lost answer, a
-- checking stay's retry (a new stay, whose detail starts empty) and a kernel restart all read the
-- same claims, so none asks for a run again or for a third re-run of the head. `status` is what
-- came of the ask: claimed (sent, or no answer read), asked (GitHub took it) or refused
-- (403/404/422, never asked again). A claim is never removed.
CREATE TABLE sortyard.check_rerun (
    repository text NOT NULL,
    run_id bigint NOT NULL CHECK (run_id > 0),
    head text NOT NULL,
    name text NOT NULL,
    status text NOT NULL DEFAULT 'claimed' CHECK (status IN ('claimed', 'asked', 'refused')),
    claimed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repository, run_id)
);
CREATE INDEX check_rerun_head ON sortyard.check_rerun (repository, head);
