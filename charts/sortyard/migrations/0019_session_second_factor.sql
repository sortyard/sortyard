-- 0019 — a session records whether a second factor was asserted for the sign-in it began from
-- (owner intent I114; SY-DEC-028 (1).3 as amended; src/sortyard/auth/evidence.py).
--
-- A deployer may accept a sign-in with no second-factor evidence (the evidence rule's
-- `accept_without_second_factor`, until the issuer can evidence one). Such a session says so:
-- second_factor_asserted false, and second_factor_waiver the rule's stated reason, so the
-- sessions begun without a second factor can be found and ended when the waiver comes off.
-- Sessions begun before this migration all had a second factor asserted (core refused any
-- other), hence the default.
ALTER TABLE sortyard.principal_session
    ADD COLUMN second_factor_asserted boolean NOT NULL DEFAULT true,
    ADD COLUMN second_factor_waiver text CHECK (second_factor_waiver <> ''),
    ADD CONSTRAINT principal_session_second_factor
        CHECK (second_factor_asserted OR second_factor_waiver IS NOT NULL);
