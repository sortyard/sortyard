-- 0014 — which stored credentials are out of capacity (SY-DEC-030, owner intent I106).
--
-- A Job that ran on a stored credential and answered `capacity` marks that credential out of
-- capacity until the reset the worker gave (an hour when none, at most 7 days). The kernel then
-- runs the item's next dispatch on the next usable credential, and waits on model-capacity only
-- when every one is marked. A row is bound to the write it describes by `marker` (the store's
-- updated_at and revision of the credential): a rotation or a removal leaves the row describing
-- an earlier credential, and it no longer counts. Keyed by the store's slot, <kind>/<name>: the
-- store, like the worker Jobs that mount it, is the installation's. Never a value.
CREATE TABLE sortyard.credential_capacity (
    slot text PRIMARY KEY CHECK (slot ~ '^[a-z]+/[a-z]+/[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$'),
    marker text NOT NULL,
    until timestamptz NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);
