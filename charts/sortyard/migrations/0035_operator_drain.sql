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

-- A stay the drain held has its limit moved on by the time held (the stage limit does not count
-- the drained time): the item workflow tells its owner the moved deadline, and it is saved on the
-- run here, so the runs API and the observer read the deadline the stay keeps. Only the item's
-- open run of `the_dispatch` moves, and only later: never back, never a closed stay's.
CREATE FUNCTION sortyard.drain_moved_deadline(
    tenant text, the_item text, the_dispatch integer, moved timestamptz
) RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM set_config('sortyard.recording_transition', 'on', true);
    UPDATE sortyard.item_run AS r SET deadline = moved
        FROM sortyard.item AS i
        WHERE i.workspace_id = tenant AND i.id = the_item
          AND r.workspace_id = i.workspace_id AND r.item_id = i.id AND r.sequence = i.sequence
          AND r.dispatch = the_dispatch AND r.left_at IS NULL
          AND r.deadline IS NOT NULL AND r.deadline < moved;
    PERFORM set_config('sortyard.recording_transition', 'off', true);
END
$$;
