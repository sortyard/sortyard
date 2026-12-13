-- 0035: the operator drain (sy-operator-drain). An operator stops the kernel dispatching worker
-- Jobs in a workspace, with a reason, to reach a quiet window (an install); resume is a separate,
-- explicit call. Starting and resuming are written to the audit log by the API.
--
-- sortyard.drain is one row per workspace while a drain is in force: who started it, when and
-- why. Nothing but resume deletes it, so it outlives a kernel or API restart and an install.
-- `quiet`, `jobs` and `checked_at` are the kernel's last look while it is in force: whether no
-- worker Job of the workspace is active or still being collected, and the names of those that
-- are. A look from before the drain started (`checked_at` < `started_at`) says nothing.
CREATE TABLE sortyard.drain (
    workspace_id text PRIMARY KEY REFERENCES sortyard.workspace (id),
    started_at timestamptz NOT NULL DEFAULT now(),
    started_by jsonb NOT NULL CHECK (jsonb_typeof(started_by) = 'object'),
    reason text NOT NULL CHECK (btrim(reason) <> ''),
    quiet boolean,
    jobs jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(jobs) = 'array'),
    checked_at timestamptz
);
