-- 0038 — the database again refuses an operator token that does not name its human: the
-- contract step 0034 promised (expand, then contract; SORTYARD-346 item 4).
--
-- 0033 added `operator_token_names_a_human` and 0034 dropped it, because the release before
-- 0033 (6a41661) writes operator and filer tokens with neither `on_behalf_of` nor `break_glass`,
-- and could still run during a rolling update or after a rollback. Every release a rollback can
-- now reach writes both columns: `auth.issue_operator_token` and the filer renewal set them
-- since 33f5e24, and every installed release since is later.
--
-- The rule 0033 states: a human-role token (the role set 0011 left) names its human and is
-- break-glass; a service-account token does neither. 0033's expression held the first half but
-- let a service-account row name a human when it was not break-glass; here both halves are
-- checked. NOT VALID, as in 0033: rows written before
-- (no `on_behalf_of`) are not rewritten or checked, and stay readable as the reserved
-- `legacy_operator` until they expire (`auth.on_behalf_of`); every new or updated row holds it.
-- It is never validated. Dropped first, so the migration is the same on any database.
ALTER TABLE sortyard.api_token DROP CONSTRAINT IF EXISTS operator_token_names_a_human;
ALTER TABLE sortyard.api_token ADD CONSTRAINT operator_token_names_a_human CHECK (
    CASE WHEN role IN ('admin', 'operator', 'viewer', 'filer')
        THEN on_behalf_of IS NOT NULL AND break_glass
        ELSE on_behalf_of IS NULL AND NOT break_glass
    END
) NOT VALID;
