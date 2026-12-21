-- 0056 — the flake registry: known flaky tests, their strikes and their fix entries
-- (sy-flake-auto-recheck, owner I141: a flaky test gets two strikes, then a fix or quarantine with
-- a ticket the same day; never just rerun).
--
-- A red check whose failed tests are all registered here is rechecked once by the CI adapter, and
-- each failure is a strike, kept once per (repository, check run): a look read again is not a new
-- strike. At the second strike the test is quarantined (it no longer holds a check red) and its
-- fix entry is filed in the same transaction. A test not registered is red as before.
CREATE TABLE sortyard.flake (
    test text PRIMARY KEY CHECK (test <> ''),
    strikes integer NOT NULL DEFAULT 0 CHECK (strikes >= 0),
    quarantined_at timestamptz,
    registered_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE sortyard.flake_strike (
    test text NOT NULL REFERENCES sortyard.flake (test),
    repository text NOT NULL,
    run_id bigint NOT NULL CHECK (run_id > 0),
    head text NOT NULL,
    struck_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (test, repository, run_id)
);
CREATE TABLE sortyard.flake_fix (
    test text PRIMARY KEY REFERENCES sortyard.flake (test),
    entry jsonb NOT NULL,
    filed_at timestamptz NOT NULL DEFAULT now()
);
