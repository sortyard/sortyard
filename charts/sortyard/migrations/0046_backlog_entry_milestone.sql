-- 0046 — a backlog entry carries a milestone (sy-backlog-milestones, owner intent I137).
--
-- A milestone is a short label a person sets when filing an entry or later
-- (createBacklogEntry, updateBacklogEntry) and filters the backlog by (listBacklog
-- `milestone`), so a project's backlog is grouped into milestones inside Sortyard. It is a
-- label, not a record: the legacy sortyard.milestone table (goal, order, state) is not
-- referenced. An admitted entry's item carries it as sortyard.item.milestone_id (0003).
--
-- A slug: a-z, 0-9 and -, 1 to 64 characters; NULL for none. Additive and nullable: the release
-- before ignores the column and its inserts leave it NULL.
--
-- Reverses with (the schema and its migration record in one transaction, so a later migrate.sh
-- applies 0046 again rather than skipping it):
--   BEGIN;
--   DROP INDEX IF EXISTS sortyard.backlog_entry_milestone;
--   ALTER TABLE sortyard.backlog_entry DROP COLUMN IF EXISTS milestone;
--   DELETE FROM sortyard.schema_migration WHERE version = '0046_backlog_entry_milestone';
--   COMMIT;
ALTER TABLE sortyard.backlog_entry ADD COLUMN milestone text
    CONSTRAINT backlog_entry_milestone_slug CHECK (milestone ~ '^[a-z0-9-]{1,64}$');
CREATE INDEX backlog_entry_milestone
    ON sortyard.backlog_entry (workspace_id, project_id, milestone);
