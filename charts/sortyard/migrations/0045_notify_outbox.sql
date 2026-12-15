-- 0045 — the notification outbox (sy-notify-outbox; SY-DEC-042 (5).6, SY-DEC-036 item 12).
--
-- An outbox row is written in the same transaction as the ledger Event that enters a
-- person-owned state, so no such Event becomes visible without its row. A row names only what
-- was entered (kind, item, seq, state): no recipient, address or answer. seq is the ledger seq
-- of the entering transition Event. sortyard.api.notify_outbox reads and drains the rows: a
-- row is drained `prepared` once its notifications are prepared, or `drained_ended` once its
-- logical stay is no longer open (the terminal drain the API service runs).
CREATE TABLE sortyard.notify_outbox (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    seq bigint NOT NULL,
    kind text NOT NULL CHECK (kind IN ('escalation', 'decision')),
    state text NOT NULL,
    written_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    drained_at timestamptz,
    drained_as text CHECK (drained_as IN ('prepared', 'drained_ended')),
    PRIMARY KEY (workspace_id, item_id, seq),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id),
    CHECK ((drained_at IS NULL) = (drained_as IS NULL))
);
CREATE INDEX notify_outbox_undrained ON sortyard.notify_outbox (workspace_id, seq)
    WHERE drained_at IS NULL;

-- record_item_transition as in 0015, and the outbox row of a transition into a person-owned
-- state, after append_event and in the same call. The already-recorded path writes nothing.
CREATE OR REPLACE FUNCTION sortyard.record_item_transition(transition jsonb, event jsonb) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    tenant text := event ->> 'workspace_id';
    the_item text := transition ->> 'item';
    next_sequence integer := (transition ->> 'sequence')::integer;
    entered timestamptz := (transition ->> 'entered_at')::timestamptz;
    existing sortyard.item%ROWTYPE;
    next_dispatch integer := COALESCE((transition ->> 'dispatch')::integer, next_sequence);
    resumed jsonb;
    recorded_event text;
    ledger_seq bigint;
BEGIN
    IF tenant IS NULL OR the_item IS NULL OR next_sequence IS NULL OR entered IS NULL THEN
        RAISE EXCEPTION 'sortyard.item: a transition names its tenant, item, sequence and entered_at'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT * INTO existing FROM sortyard.item AS i
        WHERE i.workspace_id = tenant AND i.id = the_item FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'sortyard.item: no item % in workspace %', the_item, tenant
            USING ERRCODE = 'foreign_key_violation';
    END IF;
    IF next_sequence < 1 THEN
        RAISE EXCEPTION 'sortyard.item: a transition''s sequence starts at 1, not %', next_sequence
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF event -> 'object' ->> 'kind' IS DISTINCT FROM 'item'
       OR event -> 'object' ->> 'id' IS DISTINCT FROM the_item THEN
        RAISE EXCEPTION 'sortyard.item: the event of a transition of % is about that item', the_item
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF next_sequence <= existing.sequence THEN
        -- Already recorded: it must be the same Event again. append_event then returns the
        -- original position, and refuses an Event whose content differs.
        SELECT r.event_id INTO recorded_event FROM sortyard.item_run AS r
            WHERE r.workspace_id = tenant AND r.item_id = the_item AND r.sequence = next_sequence;
        IF recorded_event IS DISTINCT FROM event ->> 'id' THEN
            RAISE EXCEPTION 'sortyard.item: transition % of % is already recorded as event %',
                next_sequence, the_item, recorded_event
                USING ERRCODE = 'unique_violation';
        END IF;
        RETURN sortyard.append_event(event);
    END IF;
    IF next_sequence <> existing.sequence + 1 THEN
        RAISE EXCEPTION 'sortyard.item: % is at transition %, cannot record %',
            the_item, existing.sequence, next_sequence
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    ledger_seq := sortyard.append_event(event);
    PERFORM set_config('sortyard.recording_transition', 'on', true);
    UPDATE sortyard.item_run AS r SET left_at = entered,
        detail = r.detail || COALESCE(NULLIF(transition -> 'left_detail', 'null'::jsonb), '{}'::jsonb)
        WHERE r.workspace_id = tenant AND r.item_id = the_item
          AND r.sequence = existing.sequence;
    -- A stay resumed (a decision sent the item back to the stay it interrupted, with the same
    -- dispatch) takes back what its owner counted on it (count_in_stay): the count belongs to
    -- the stay, not to the run that recorded it.
    SELECT r.detail -> 'kept' INTO resumed FROM sortyard.item_run AS r
        WHERE r.workspace_id = tenant AND r.item_id = the_item AND r.dispatch = next_dispatch
          AND r.sequence < next_sequence
        ORDER BY r.sequence DESC LIMIT 1;
    IF jsonb_typeof(resumed) IS DISTINCT FROM 'object' THEN
        resumed := NULL;
    END IF;
    INSERT INTO sortyard.item_run
        (workspace_id, item_id, sequence, state, state_kind, owner, limit_text, reason,
         from_state, cause, entered_at, event_id, dispatch, attempt, action, detail, deadline)
    VALUES
        (tenant, the_item, next_sequence, transition ->> 'state', transition ->> 'state_kind',
         transition ->> 'owner',
         transition ->> 'limit', transition ->> 'reason', transition ->> 'from_state',
         transition ->> 'cause', entered, event ->> 'id',
         next_dispatch,
         COALESCE((transition ->> 'attempt')::integer, 1),
         transition ->> 'action',
         COALESCE(NULLIF(transition -> 'detail', 'null'::jsonb), '{}'::jsonb)
             || COALESCE(resumed || jsonb_build_object('kept', resumed), '{}'::jsonb),
         (transition ->> 'deadline')::timestamptz);
    -- The durable trigger of SY-DEC-042 (5).6: entering a person-owned state writes its outbox
    -- row with the Event, in this call. Not for a resumed stay (a decision pass handing the
    -- item back to the stay it interrupted is the same logical stay, (2).3), nor for a state
    -- the item was already in. The decision state (owner decision-service) never writes one.
    IF transition ->> 'owner' = 'person'
       AND COALESCE((transition ->> 'resumed')::boolean, false) IS FALSE
       AND (transition ->> 'state') IS DISTINCT FROM existing.state THEN
        INSERT INTO sortyard.notify_outbox (workspace_id, item_id, seq, kind, state)
        VALUES (tenant, the_item, ledger_seq,
                CASE WHEN transition ->> 'state' = 'escalated' THEN 'escalation'
                     ELSE 'decision' END,
                transition ->> 'state')
        ON CONFLICT DO NOTHING;
    END IF;
    UPDATE sortyard.item AS i SET
        state = transition ->> 'state',
        state_kind = transition ->> 'state_kind',
        owner = transition ->> 'owner',
        limit_text = transition ->> 'limit',
        reason = transition ->> 'reason',
        entered_at = entered,
        sequence = next_sequence
        WHERE i.workspace_id = tenant AND i.id = the_item;
    PERFORM set_config('sortyard.recording_transition', 'off', true);
    RETURN ledger_seq;
END
$$;
