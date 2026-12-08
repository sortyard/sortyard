-- 0028: the pull request a withdrawn item left open, closed with the reason (12-08 trial).
--
-- The kernel's withdrawn-pull loop (sortyard.lane.withdrawn) comments on the pull request a
-- withdrawn item's record left open (item_run.detail.left_open, pull_state "open"), giving why
-- the item was withdrawn, and closes it; the branch is kept. One row per such item: the pull
-- request it acted on (the recorded number), whether the comment was posted (so a retried close
-- never posts it twice), when it was done and whether it closed the pull request (false: it was
-- closed or merged already), and when it was last tried (a failing item goes behind the others).
-- Nothing is written to the item's timeline: a withdrawn item's last Event stays its ending.
CREATE TABLE sortyard.withdrawn_pull (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    pull_number integer NOT NULL,
    commented_at timestamptz,
    done_at timestamptz,
    closed boolean,
    attempted_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);
