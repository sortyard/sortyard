-- 0017 — principals, acting identities and workspaces (SY-DEC-028 (2); build entry 3,
-- sy-principals-acting-identities).
--
-- A principal is one accountable human, keyed by the (issuer, subject) an auth adapter asserts
-- (SY-DEC-028 (1).2); display name and email are hints, never keys. A principal acts directly
-- or through acting identities (a digital twin, an agent): separate records, each belonging to
-- exactly one principal in one workspace, carrying a rights set that only narrows its
-- principal's (src/sortyard/principals.py: effective = principal_rights ∩ identity_rights).
-- Roles bind to the principal through its membership of a workspace, never to an identity.
--
-- A removed member's membership row is deleted; their acting identities and sessions in that
-- workspace are kept, revoked (revoked_at), so what they did stays attributable.
CREATE TABLE sortyard.principal (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    issuer text NOT NULL CHECK (issuer <> ''),
    subject text NOT NULL CHECK (subject <> ''),
    -- human: a person who signs in. system: a workspace's reserved non-human principal for
    -- pre-run machine actions (SY-DEC-028 (4).2); it never holds a role (see workspace_member).
    kind text NOT NULL DEFAULT 'human' CHECK (kind IN ('human', 'system')),
    display_name text,
    email text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (issuer, subject),
    -- The target of workspace_member's composite key, which keeps system principals out.
    UNIQUE (id, kind)
);

CREATE TABLE sortyard.workspace_member (
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    principal_id text NOT NULL,
    -- Always 'human': a system principal cannot be a member, so it can hold no role.
    principal_kind text NOT NULL DEFAULT 'human' CHECK (principal_kind = 'human'),
    role text NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'viewer')),
    -- The project the member's writes are confined to (SY-DEC-021's project scope, kept by
    -- session authorization; SY-DEC-028 (2).2); null: the whole workspace.
    project_scope text CHECK (project_scope <> ''),
    joined_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, principal_id),
    FOREIGN KEY (principal_id, principal_kind) REFERENCES sortyard.principal (id, kind)
);
CREATE INDEX workspace_member_owners ON sortyard.workspace_member (workspace_id)
    WHERE role = 'owner';

CREATE TABLE sortyard.acting_identity (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    principal_id text NOT NULL REFERENCES sortyard.principal (id),
    -- Open: digital twin, agent, ... (SY-DEC-028 (2).5).
    kind text NOT NULL CHECK (kind <> ''),
    name text NOT NULL CHECK (name <> ''),
    -- The rights it may use, a subset of its principal's at creation (wider is refused, never
    -- clipped); always checked against the principal's rights at the time of use.
    rights text[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz,
    UNIQUE (workspace_id, principal_id, name)
);
CREATE INDEX acting_identity_principal ON sortyard.acting_identity (workspace_id, principal_id);

-- A single-use, expiring, role-carrying invite. Only the code's SHA-256 is kept; the code is
-- given once, to the inviter. The invitee redeems it signed in through the configured auth
-- adapter, so a second factor is already required.
CREATE TABLE sortyard.workspace_invite (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    code_sha256 text NOT NULL UNIQUE CHECK (code_sha256 ~ '^[0-9a-f]{64}$'),
    role text NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'viewer')),
    invited_by text NOT NULL REFERENCES sortyard.principal (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    CHECK (expires_at > created_at),
    accepted_at timestamptz,
    accepted_by text REFERENCES sortyard.principal (id),
    CHECK ((accepted_at IS NULL) = (accepted_by IS NULL)),
    revoked_at timestamptz
);

-- A principal's signed-in session in one workspace, started from an assertion core accepted
-- (sortyard.auth.session.accept: second factor asserted). Only the token's SHA-256 is kept.
-- A session ends at its expiry, when revoked (sign-out, removal), or at the next check once
-- its principal is no longer a member.
CREATE TABLE sortyard.principal_session (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    principal_id text NOT NULL REFERENCES sortyard.principal (id),
    token_sha256 text NOT NULL UNIQUE CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz
);
CREATE INDEX principal_session_principal ON sortyard.principal_session (workspace_id, principal_id);
