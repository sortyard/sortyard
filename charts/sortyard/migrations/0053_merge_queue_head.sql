-- 0053 — the merge queue's state of a head is the item's and the head's
-- (sy-merge-queue-retry-reenqueue).
--
-- The merge adapter keeps what it saw of a head in GitHub's merge queue here, by workspace,
-- item and head: never by stay or dispatch. A write lands whatever stay the item is in (an
-- observer's look whose stay closed while it ran still counts), and every merge call of that
-- head reads it, a retry in a new dispatch included. One row per head, so a second head in one
-- stay never overwrites the first's.
--   queued      the merge group's commit when the head was enqueued ('' when GitHub named
--               none); NULL: never enqueued.
--   seen        how many removals of the head GitHub had recorded when it was enqueued: a later
--               look reads only the removals after.
--   removed     a removal by no check or conflict (an operator's, the queue cleared) once seen:
--               what GitHub said of it. Never cleared: the head is never enqueued again.
--   ejected_at  the item's sequence when an ejection (a failed merge_group check, a conflict in
--               the queue) of the head was answered (back to its checks). The enqueue is spent
--               only once the item has entered a checking stay after it; until then every call
--               (a retry in a new dispatch too) answers the ejection again and never enqueues.
--
-- Reverses with (the schema and its migration record in one transaction, so a later migrate.sh
-- applies 0053 again rather than skipping it):
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.merge_queue_head;
--   DELETE FROM sortyard.schema_migration WHERE version = '0053_merge_queue_head';
--   COMMIT;
CREATE TABLE sortyard.merge_queue_head (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    head text NOT NULL,
    queued text,
    seen integer CHECK (seen >= 0),
    removed text,
    ejected_at integer,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, head),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);
