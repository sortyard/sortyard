-- 0013 — Claude Code sign-in flows (owner intents I96, I106).
--
-- A Claude sign-in is a flow like Codex's (0012), but nothing of the provider's grant is kept
-- here: the authorize URL, the code the person pastes and the CLI's progress pass through the
-- chart-made channel Secret between the API and the sign-in Job, and the token goes from the
-- Job straight to the credential store. One Claude flow is pending at a time in a release,
-- since there is one channel.
ALTER TABLE sortyard.sign_in_flow DROP CONSTRAINT sign_in_flow_provider_check;
ALTER TABLE sortyard.sign_in_flow ADD CONSTRAINT sign_in_flow_provider_check
    CHECK (provider IN ('codex', 'claude'));
CREATE UNIQUE INDEX sign_in_flow_one_claude ON sortyard.sign_in_flow (provider)
    WHERE state = 'pending' AND provider = 'claude';
