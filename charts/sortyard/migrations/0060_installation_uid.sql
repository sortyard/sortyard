-- 0060 — a random identity of this installation's own (sy-command-runs-resume).
--
-- Workspace and item ids are unique within one database only. What the kernel keeps in a cluster
-- for longer than a Job, in a namespace another installation may use too (the volume a command
-- item keeps), is named and marked with this id as well, so no installation takes another's for
-- its own. (The id in sortyard.installation is an operator's to write, and may be the same in
-- two.) Made once, here, and never changed: a database restored from a backup is still the same
-- installation. A copy that is to run beside the original needs an id of its own:
--   UPDATE sortyard.installation_uid SET id = gen_random_uuid();
CREATE TABLE sortyard.installation_uid (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    id uuid NOT NULL DEFAULT gen_random_uuid()
);
INSERT INTO sortyard.installation_uid DEFAULT VALUES;
