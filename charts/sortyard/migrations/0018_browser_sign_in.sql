-- 0018 — people sign in to the console through the configured auth adapter (owner intent I107;
-- SY-DEC-028 (1), and build entry 6's first-owner claim; src/sortyard/api/signin.py).
--
-- browser_sign_in: one browser sign-in begun (POST /v1/auth/start) and not yet finished. The
-- adapter keeps no state between `begin` and `complete`, so the request it made (the PKCE
-- verifier, the nonce, the redirect URI) is kept here, server side, never in the browser. The
-- row is found by the SHA-256 of the `state` the issuer sends back, and used once: the callback
-- deletes it. It belongs to the browser that began it: the SHA-256 of a random value held in
-- that browser's cookie must match (login CSRF). A row lives 10 minutes at most (the adapter's
-- own request lifetime); expired rows are deleted whenever a sign-in begins.
CREATE TABLE sortyard.browser_sign_in (
    state_sha256 text PRIMARY KEY CHECK (state_sha256 ~ '^[0-9a-f]{64}$'),
    browser_sha256 text NOT NULL CHECK (browser_sha256 ~ '^[0-9a-f]{64}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    redirect_uri text NOT NULL,
    nonce text NOT NULL,
    code_verifier text NOT NULL,
    -- The first-owner claim code the person entered with this sign-in (its SHA-256), redeemed
    -- at the callback once the sign-in is verified; null for an ordinary sign-in.
    claim_sha256 text CHECK (claim_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    CHECK (expires_at > created_at)
);
CREATE INDEX browser_sign_in_expiry ON sortyard.browser_sign_in (expires_at);

-- owner_claim: a workspace's first owner, declared by an operator (`sortyard-api
-- --declare-owner`) as an issuer and a verified email or an expected subject, with a
-- single-use, expiring claim code delivered out of band (SY-DEC-028 (4).3). The declared human
-- holds no role and no session until they sign in through the adapter, with a second factor
-- asserted, and present the code: the sign-in must be from the declared issuer and match the
-- declared subject, or carry the declared email as verified. Only the code's SHA-256 is kept.
-- Each presentation that does not match counts an attempt; at the limit the claim is spent.
CREATE TABLE sortyard.owner_claim (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    issuer text NOT NULL CHECK (issuer <> ''),
    email text CHECK (email <> ''),
    subject text CHECK (subject <> ''),
    CHECK (email IS NOT NULL OR subject IS NOT NULL),
    code_sha256 text NOT NULL UNIQUE CHECK (code_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    CHECK (expires_at > created_at),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    redeemed_at timestamptz,
    redeemed_by text REFERENCES sortyard.principal (id),
    CHECK ((redeemed_at IS NULL) = (redeemed_by IS NULL))
);
CREATE INDEX owner_claim_workspace ON sortyard.owner_claim (workspace_id);
