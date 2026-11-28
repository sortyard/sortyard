-- 0005 — what an item was admitted with, as asked (SY-V3-ESCALATION-FREES-SLOT, SORTYARD-262).
--
-- An item admitted with `replaces` takes over the links of the items that waited on the
-- replaced one, so an item's links can change after it is admitted. Admitting the same id
-- again is still compared with what it was admitted with: its blocked_by as asked and the item
-- it replaced. A row written before this migration has neither, and is compared with its links
-- as they are (as before).
ALTER TABLE sortyard.item_spec ADD COLUMN admitted_links text[];
ALTER TABLE sortyard.item_spec ADD COLUMN replaces text;
