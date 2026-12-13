-- 0037 — a backlog entry keeps the needs its item declares (estate-gitops#389 review).
--
-- An item lists needs against its lane's capability file (admitItem `needs`, e.g. a service or a
-- secret the lane must offer). Until now an entry did not keep them: only an admission's body
-- could give them, so an entry admitted with no body (the feeder, a person's plain admit) started
-- an item with none, and the lane's capability check never saw them. The entry now keeps them;
-- admission takes them unless its body names others. Additive, with a default: the release
-- before ignores the column and its inserts take the empty list.
ALTER TABLE sortyard.backlog_entry ADD COLUMN needs text[] NOT NULL DEFAULT '{}';
