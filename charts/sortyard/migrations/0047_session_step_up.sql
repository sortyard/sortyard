-- 0047 — a session records when its second factor was presented, and how that time was known
-- (sy-step-up-signin; SY-DEC-042 (4).5, build entry 10; src/sortyard/auth/stepup.py).
--
-- principal_session.second_factor_at: the time the assertion's second factor was presented
-- (or, short of that, the authentication time it was read from). second_factor_at_source:
-- `factor` when the adapter's step-up rule evidenced that the factor itself was presented at
-- that time, `auth_time` when only the authentication time was read, `issued_at` when it fell
-- back to the token's issue time. Only `factor` within the step-up age passes a step-up check.
-- A step-up re-authentication through the browser updates both on the existing session.
-- Rows from before this migration stay null: never fresh.
--
-- browser_sign_in.step_up_session_id / step_up_requested_at: a begun sign-in that steps up the
-- browser's existing session (POST /v1/auth/start with step_up=1), the session it updates and
-- when the re-authentication was asked for; both null for an ordinary sign-in.
--
-- Additive and nullable: the release before ignores the columns.
--
-- Reverses with (the schema and its migration record in one transaction):
--   BEGIN;
--   ALTER TABLE sortyard.browser_sign_in DROP COLUMN IF EXISTS step_up_requested_at,
--       DROP COLUMN IF EXISTS step_up_session_id;
--   ALTER TABLE sortyard.principal_session DROP COLUMN IF EXISTS second_factor_at_source,
--       DROP COLUMN IF EXISTS second_factor_at;
--   DELETE FROM sortyard.schema_migration WHERE version = '0047_session_step_up';
--   COMMIT;
ALTER TABLE sortyard.principal_session
    ADD COLUMN second_factor_at timestamptz,
    ADD COLUMN second_factor_at_source text
        CONSTRAINT principal_session_second_factor_at_source
        CHECK (second_factor_at_source IN ('factor', 'auth_time', 'issued_at'));
ALTER TABLE sortyard.browser_sign_in
    ADD COLUMN step_up_session_id text REFERENCES sortyard.principal_session (id)
        ON DELETE CASCADE,
    ADD COLUMN step_up_requested_at timestamptz,
    ADD CONSTRAINT browser_sign_in_step_up
        CHECK ((step_up_session_id IS NULL) = (step_up_requested_at IS NULL));
