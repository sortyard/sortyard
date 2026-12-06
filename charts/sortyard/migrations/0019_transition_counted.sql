-- 0019 — each recorded transition is exported once (sy-observability-export).
--
-- The kernel service counts a transition (its count, its time in state and its span) when the
-- ledger holds its run row. It claims the transition here, in the transaction that reads the
-- row: the highest sequence of each item already counted. An item's transitions are recorded in
-- order (one is recorded only after the one before it), so a retried record step (a withdrawal
-- whose Job cleanup failed after it committed), overlapping attempts at one sequence, and a
-- restarted kernel find it claimed and count nothing more.
CREATE TABLE sortyard.transition_counted (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    sequence integer NOT NULL,
    PRIMARY KEY (workspace_id, item_id)
);
