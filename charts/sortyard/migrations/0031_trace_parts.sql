-- 0031: each span of an item's trace is sent once it has ended, while the item still runs
-- (lead decision 2026-12-08, owner intent I123, the traces addendum).
--
-- sortyard.trace_part_sent is one row per span the exporter queued before its item ended (and
-- per span queued with the root when it ended): `part` is `stay:<sequence>` or
-- `job:<dispatch>:<attempt>`. A row is written before its span is queued, so each span is sent
-- once. Names and numbers only.
CREATE TABLE sortyard.trace_part_sent (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    part text NOT NULL CHECK (part ~ '^(stay:[0-9]+|job:[0-9]+:[0-9]+)$'),
    sent_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, part),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);
