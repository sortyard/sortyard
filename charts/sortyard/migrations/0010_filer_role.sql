-- 0010 — the operator role `filer` (owner ask: his own agent files ad-hoc work).
--
-- An API token carries its role; the role set of 0002 gains `filer`, an operator-account role
-- that may file backlog entries and read, and nothing else (src/sortyard/api/permissions.py).
ALTER TABLE sortyard.api_token DROP CONSTRAINT api_token_role_check;
ALTER TABLE sortyard.api_token ADD CONSTRAINT api_token_role_check CHECK (role IN (
    'admin', 'operator', 'viewer', 'filer', 'conductor', 'build-worker', 'sensor',
    'grooming-agent'
));
