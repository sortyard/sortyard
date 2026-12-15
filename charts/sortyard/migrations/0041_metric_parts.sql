-- 0041: the parts of an item the kernel's meter has counted (SY-DEC-036 item 13, the metrics
-- half of components/04; sy-observability-export-v2).
--
-- sortyard.metric_part_counted is one row per part whose metric points the exporter queued:
-- `part` is `stay:<sequence>`, `job:<dispatch>:<attempt>` or `item` (the item ended). A row is
-- written before its points are queued, so each part is counted once. It is apart from
-- trace_part_sent (0031) and trace_sent: counting a part never marks its span sent, so a
-- tracer configured later still sends it. Names and numbers only.
CREATE TABLE sortyard.metric_part_counted (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    part text NOT NULL CHECK (part ~ '^(item|stay:[0-9]+|job:[0-9]+:[0-9]+)$'),
    counted_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, part),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);
