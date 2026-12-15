-- 0046 — the branch each admission of an item pushes to (sy-branch-reuse-after-merge).
--
-- A build never reuses a branch whose pull request is an earlier admission's (merged, closed or
-- left open): the push adapter names the admission's branch, `sortyard/<item>` or the first of
-- `sortyard/<item>+2`, `+3`, ... free of such a pull request, the first time it is asked, and
-- keeps it here before any Job of the admission is briefed. Every later Job, look and restart
-- reads it back from here, so a pull request opened afterwards on another name never moves the
-- admission off the branch its commits were pushed to (runner doctrine R5). A row is written
-- once and never changed; a name is kept for one admission only.
CREATE TABLE sortyard.item_branch (
    repository text NOT NULL,
    item_id text NOT NULL,
    admitted_at timestamptz NOT NULL,
    branch text NOT NULL,
    kept_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (repository, item_id, admitted_at),
    UNIQUE (repository, branch)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON sortyard.item_branch
    FOR EACH STATEMENT EXECUTE FUNCTION sortyard.refuse('rows are written once, when a branch is named');
