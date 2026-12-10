-- 0033 — operator tokens name an accountable human and are flagged break-glass
-- (SY-DEC-028 (4).3, build entry 6 `sy-bootstrap-first-owner`).
--
-- Operator tokens remain only for bootstrap and break-glass (SY-DEC-028 (1).6): each is issued
-- for a named human (`--on-behalf-of`, required; the API refuses one without it at issue), and
-- its actions are flagged `break_glass` (4).3. Service-account tokens (conductor, worker,
-- sensor, grooming) carry no principal and take their attribution from the run or the system
-- principal, so they are never break-glass.
--
-- Two columns on the token row:
-- - `on_behalf_of` names the accountable human an operator token was issued for. It is the
--   party every action the token takes is `on_behalf_of` (SY-DEC-028 (4).3). It is required of
--   an operator token (admin/operator/viewer/filer role) and absent on a service-account token.
-- - `break_glass` marks an operator token, so every AuditLog entry and ledger Event of an action
--   it takes carries the flag.
ALTER TABLE sortyard.api_token
    ADD COLUMN on_behalf_of jsonb,
    ADD COLUMN break_glass boolean NOT NULL DEFAULT false;

-- A new operator token (a human role) names its human and is break-glass; a service-account
-- token (an agent role) does neither. The role set is the one 0011 left. The constraint is NOT
-- VALID: it holds every new row, but is not checked against rows written before this migration,
-- which have no on_behalf_of (they are short-lived and attributed to the reserved
-- `legacy_operator` until they expire, `auth.on_behalf_of`); it is never validated, so a token
-- from before build entry 6 is still honoured until its own expiry, and no new token escapes it.
ALTER TABLE sortyard.api_token ADD CONSTRAINT operator_token_names_a_human CHECK (
    (role IN ('admin', 'operator', 'viewer', 'filer'))
    = (on_behalf_of IS NOT NULL AND break_glass)
) NOT VALID;
