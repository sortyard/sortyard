-- 0033: a workspace's machine principal (sy-automation-principal; lead decision 2026-12-09).
--
-- A machine principal is automation's own accountable party (canaries, the builder's
-- admissions): declared in the workspace's bootstrap file (sortyard.api.bootstrap), a member
-- with role `member` (no admin, no shared-credential write), reached by an operator token of
-- its own role binding (sortyard.api.auth): what it does is on its own behalf, never a
-- person's. It never signs in (`principals.ensure_principal` is for humans only), and is never
-- invited. The reserved `system` principal still holds no role.
--
-- Rollback: delete the machine members, their role bindings' tokens and bindings, and the
-- machine principals (none is referenced once its run bindings are gone), then restore the
-- two checks of 0017.
ALTER TABLE sortyard.principal DROP CONSTRAINT principal_kind_check;
ALTER TABLE sortyard.principal
    ADD CONSTRAINT principal_kind_check CHECK (kind IN ('human', 'system', 'machine'));

ALTER TABLE sortyard.workspace_member DROP CONSTRAINT workspace_member_principal_kind_check;
ALTER TABLE sortyard.workspace_member
    ADD CONSTRAINT workspace_member_principal_kind_check
    CHECK (principal_kind IN ('human', 'machine'));
