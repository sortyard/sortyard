-- 0022 — a queued item's inputs are amended in place (DECISIONS.md SY-DEC-040, I117 amendment,
-- P5: "a queued job is amended in place"; sy-queued-amend).
--
-- An item's inputs are fixed at admission (sortyard.item_spec, written once) and changed only by
-- an amendment (amendItem), and only while the item has not started work. Each amendment is a
-- new input version of the item, written here beside item_spec and never changed: version 1 is
-- item_spec itself, version 2 the first amendment, and so on. A version holds every amendable
-- input whole (the spec, the scope, the blocked_by links and the priority), so the latest
-- version is the item's inputs of now and the one before it is what it replaced. The links of
-- the latest version are also the item's rows in sortyard.item_link, which the scheduler and
-- the queue read; the item keeps its id, its row and its place (sortyard.item.position).
CREATE TABLE sortyard.item_input (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    version integer NOT NULL CHECK (version >= 2),
    spec jsonb NOT NULL CHECK (jsonb_typeof(spec) = 'object'),
    -- The repositories and paths the item may change (P10); null when none was given.
    scope jsonb CHECK (scope IS NULL OR jsonb_typeof(scope) = 'object'),
    blocked_by text[] NOT NULL,
    priority integer,
    -- Who amended, with the role the token carried, and why.
    amended_by jsonb NOT NULL CHECK (jsonb_typeof(amended_by) = 'object'),
    reason text NOT NULL CHECK (reason <> ''),
    amended_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, version),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item_spec (workspace_id, item_id)
);
CREATE TRIGGER immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON sortyard.item_input
    FOR EACH STATEMENT EXECUTE FUNCTION sortyard.refuse('input versions are written once');
