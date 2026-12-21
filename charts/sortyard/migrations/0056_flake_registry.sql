-- 0056 — the flake registry: strikes, quarantines and fix entries of known flaky tests
-- (sy-flake-auto-recheck, owner I141: a flaky test gets two strikes, then a fix or quarantine with
-- a ticket the same day; never just rerun).
--
-- A test is a known flake only where the flake-signatures definition that applies to the item's
-- project (`sortyard.definitions`, adopted per workspace or project) names that exact test id for
-- the item's repository (set membership: no pattern over the check's output). Its state here is
-- kept per (workspace, project, repository, test): a test id in another workspace, project or
-- repository is another test, whose strikes are never these. A strike is kept once per check run;
-- at the second strike the test is quarantined and its fix entry is filed in the same
-- transaction, as an open backlog entry of the project (`backlog_id`: 'flake-fix-' and 12 hex
-- characters of sha256(repository + test id), a prefix only the flake filer names; filed once, a
-- later quarantine records its strike on that ticket). A test not registered is red as before.
CREATE TABLE sortyard.flake (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    project_id text NOT NULL,
    repository text NOT NULL CHECK (repository <> ''),
    test text NOT NULL CHECK (test <> ''),
    strikes integer NOT NULL DEFAULT 0 CHECK (strikes >= 0),
    quarantined_at timestamptz,
    registered_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, project_id, repository, test)
);
CREATE TABLE sortyard.flake_strike (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repository text NOT NULL,
    test text NOT NULL,
    run_id bigint NOT NULL CHECK (run_id > 0),
    item_id text NOT NULL,
    head text NOT NULL,
    struck_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, project_id, repository, test, run_id),
    FOREIGN KEY (workspace_id, project_id, repository, test)
        REFERENCES sortyard.flake (workspace_id, project_id, repository, test)
);
CREATE TABLE sortyard.flake_fix (
    workspace_id text NOT NULL,
    project_id text NOT NULL,
    repository text NOT NULL,
    test text NOT NULL,
    entry jsonb NOT NULL,
    -- The project's backlog entry filed for it (the discoverable ticket), when one was filed.
    backlog_id text,
    filed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, project_id, repository, test),
    FOREIGN KEY (workspace_id, project_id, repository, test)
        REFERENCES sortyard.flake (workspace_id, project_id, repository, test)
);
