-- 0058 — tokens bound to one acting identity (sy-agent-identity-token; lead decision 2026-12-21).
--
-- `sortyard-api --issue-identity-token <identity-id> --ttl <seconds>` issues a bearer token bound
-- to one acting identity (sortyard.acting_identity, 0017), so an unattended agent acts as itself:
-- a request with it has actor kind identity, on behalf of the identity's principal. Its rights are
-- read at each request (the identity's rights intersected with its principal's membership, as
-- `auth.act_as` computes them), never stored here. Only the token's SHA-256 is kept; its value is
-- printed once, at issue. The token is refused once its identity is revoked (`revoked_at` there)
-- or its principal is no longer a member of the workspace, and once it expires or is revoked here.
-- Break-glass operator tokens (sortyard.api_token) are unchanged.
CREATE TABLE sortyard.identity_token (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    token_sha256 text NOT NULL UNIQUE CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    acting_identity_id text NOT NULL REFERENCES sortyard.acting_identity (id),
    issued_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz
);

CREATE INDEX identity_token_identity ON sortyard.identity_token (acting_identity_id);
