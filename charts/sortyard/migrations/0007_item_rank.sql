-- 0007 — the queue order an operator can change (SY-API-ITEM-RERANK).
--
-- `position` is an identity column fixed at admission. The scheduler now orders a lane's
-- startable items by `rank`, ties by position. An item is admitted at the bottom (above every
-- rank its workspace holds); rankItem moves it while it has not started. A row written before
-- this migration is ranked as it was ordered: by its position.
ALTER TABLE sortyard.item ADD COLUMN rank double precision;
UPDATE sortyard.item SET rank = position::double precision * 1024;
ALTER TABLE sortyard.item ALTER COLUMN rank SET NOT NULL;

CREATE FUNCTION sortyard.item_rank_default() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.rank IS NULL THEN
        SELECT COALESCE(max(rank), 0) + 1024 INTO NEW.rank
          FROM sortyard.item WHERE workspace_id = NEW.workspace_id;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER item_rank_default BEFORE INSERT ON sortyard.item
    FOR EACH ROW EXECUTE FUNCTION sortyard.item_rank_default();
