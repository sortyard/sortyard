-- 0010 — what a review noticed is kept on its own run (SY-DEC-024).
--
-- record_item_transition as in 0004, and the run it closes now also takes the transition's
-- `left_detail`, when it has one, into its detail: a verify round's report and the findings it
-- noticed that do not block the merge are kept on the reviewing run that found them, not on
-- the run that follows. A transition without `left_detail` closes its run as before.
CREATE OR REPLACE FUNCTION sortyard.record_item_transition(transition jsonb, event jsonb) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    tenant text := event ->> 'workspace_id';
    the_item text := transition ->> 'item';
    next_sequence integer := (transition ->> 'sequence')::integer;
    entered timestamptz := (transition ->> 'entered_at')::timestamptz;
    existing sortyard.item%ROWTYPE;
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
    INSERT INTO sortyard.item_run
        (workspace_id, item_id, sequence, state, state_kind, owner, limit_text, reason,
         from_state, cause, entered_at, event_id, dispatch, attempt, action, detail, deadline)
    VALUES
        (tenant, the_item, next_sequence, transition ->> 'state', transition ->> 'state_kind',
         transition ->> 'owner',
         transition ->> 'limit', transition ->> 'reason', transition ->> 'from_state',
         transition ->> 'cause', entered, event ->> 'id',
         COALESCE((transition ->> 'dispatch')::integer, next_sequence),
         COALESCE((transition ->> 'attempt')::integer, 1),
         transition ->> 'action',
         COALESCE(NULLIF(transition -> 'detail', 'null'::jsonb), '{}'::jsonb),
         (transition ->> 'deadline')::timestamptz);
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
