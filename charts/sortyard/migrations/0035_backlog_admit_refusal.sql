-- 0035 — why the feeder (`sortyard-feeder`) is not admitting an entry (owner intent I127).
--
-- A lane that opts in is fed: whenever it has a free slot, its next ready backlog entry is
-- admitted through the API. An admission the API refuses is kept here with the entry as it stood
-- (`entry_updated_at`), so the entry is not tried again on every pass, only once it changes (or
-- after a while; src/sortyard/services/feeder.py). It is also where reports and the console read
-- why an entry is not being picked up. One row per entry: the latest refusal.
CREATE TABLE sortyard.backlog_admit_refusal (
    workspace_id text NOT NULL,
    entry_id text NOT NULL,
    entry_updated_at timestamptz NOT NULL,
    status integer NOT NULL CHECK (status BETWEEN 400 AND 499),
    reason text NOT NULL,
    refused_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, entry_id),
    FOREIGN KEY (workspace_id, entry_id)
        REFERENCES sortyard.backlog_entry (workspace_id, id) ON DELETE CASCADE
);
