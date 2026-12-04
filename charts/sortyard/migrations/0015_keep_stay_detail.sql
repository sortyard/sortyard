-- 0015 — an owner keeps a count in its open stay's detail (sy-merge-refusal-reobserve).
--
-- The merge adapter counts GitHub's refusals of one head in the merging stay's detail
-- (`refusals`), so the count survives a restarted kernel and a fresh adapter: the observer
-- reads the stay's detail back with every open stay.
--
-- count_in_stay adds one to the count of `head` under `key` in the detail of the item's
-- current run, only while that run is the open stay of `dispatch` (a write for a stay the item
-- has left changes nothing, and answers NULL). The count of another head starts again at one;
-- `said` NULL resets it to zero. It is one UPDATE computed from the row it changes, so two
-- observations of one stay at once (the owner's call and the poller's look) each add their
-- own: under READ COMMITTED the second waits for the first and counts on top of it. What it
-- writes is also kept under `kept`, which a resumed stay takes back (below).
CREATE OR REPLACE FUNCTION sortyard.count_in_stay(
    tenant text, the_item text, the_dispatch integer, the_key text, the_head text, the_said text
) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    counted integer;
BEGIN
    PERFORM set_config('sortyard.recording_transition', 'on', true);
    UPDATE sortyard.item_run AS r SET detail = (
        SELECT COALESCE(r.detail, '{}'::jsonb) || jsonb_build_object(the_key, c.value)
            || jsonb_build_object('kept', COALESCE(
                CASE WHEN jsonb_typeof(r.detail -> 'kept') = 'object' THEN r.detail -> 'kept' END,
                '{}'::jsonb) || jsonb_build_object(the_key, c.value))
        FROM (SELECT jsonb_strip_nulls(jsonb_build_object(
            'head', the_head,
            'count', CASE
                WHEN the_said IS NULL THEN 0
                WHEN r.detail -> the_key ->> 'head' IS NOT DISTINCT FROM the_head
                     AND jsonb_typeof(r.detail -> the_key -> 'count') = 'number'
                THEN GREATEST(floor((r.detail -> the_key ->> 'count')::numeric)::integer, 0) + 1
                ELSE 1 END,
            'said', the_said)) AS value) AS c)
        FROM sortyard.item AS i
        WHERE i.workspace_id = tenant AND i.id = the_item
          AND r.workspace_id = i.workspace_id AND r.item_id = i.id AND r.sequence = i.sequence
          AND r.dispatch = the_dispatch AND r.left_at IS NULL
        RETURNING (r.detail -> the_key ->> 'count')::integer INTO counted;
    PERFORM set_config('sortyard.recording_transition', 'off', true);
    RETURN counted;
END
$$;

-- record_item_transition as in 0010, and a run that resumes a stay (its dispatch is an
-- earlier run's) starts from that stay's `kept` on top of the workflow's detail.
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
