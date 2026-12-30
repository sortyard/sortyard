-- 0061: the pull request an ended attempt left, closed with one line that says so (SY-DEC-049).
--
-- An item whose fix brought it no closer to merging, or that a person started over, builds again
-- from the base on a branch of its own. The record step that begins the new attempt writes one
-- row here, in the same transaction: the attempt that ended, the branch it leaves (kept) and why.
-- The kernel's loop beside the observer (sortyard.lane.withdrawn) finds that branch's pull
-- request, comments and closes it. As in withdrawn_pull (0028), the comment is marked, so a
-- retried close never posts it twice, and a failing one goes behind the others. A branch with no
-- pull request is looked at again until some time after `left_at`: one being opened as the attempt
-- ended, or not listed by GitHub yet, is closed too.
--
-- Rolling back (only to undo this migration; an older kernel ignores the table):
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.attempt_pull;
--   DELETE FROM sortyard.schema_migration WHERE version = '0061_attempt_pull';
--   COMMIT;
CREATE TABLE sortyard.attempt_pull (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    attempt integer NOT NULL,
    repository text NOT NULL,
    branch text NOT NULL,
    reason text NOT NULL,
    left_at timestamptz NOT NULL DEFAULT now(),
    commented_at timestamptz,
    done_at timestamptz,
    closed boolean,
    attempted_at timestamptz,
    PRIMARY KEY (workspace_id, item_id, attempt),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);
