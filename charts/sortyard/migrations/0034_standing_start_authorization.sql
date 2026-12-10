-- 0034 — standing start authorization and run-binding enforcement (SY-DEC-028 (4).2; build
-- entry 7, sy-standing-start-authorization; src/sortyard/standing_start.py).
--
-- A standing start authorization is a named principal's own consent, created in their own
-- session, for a workspace rule on which admitted items the system may dispatch unattended on
-- their behalf (SY-DEC-028 (4).2). An admitted item with no human start is dispatched only
-- under a covering authorization; the dispatched run is bound to the authorization's principal.
--
-- An authorization never widens its creator: its `rights` are the narrowing intersection
-- `principal ∩ creating identity ∩ named identity`, computed and frozen at creation from the
-- rights each held then (`src/sortyard/standing_start.py`). An owner or admin may request or
-- revoke one but never name another principal in it: `created_by` and `principal_id` are the
-- same human for a self-made authorization, and the (2).4 table's `standing.manage` right lets
-- an owner or admin request one for themselves, never for another. Personal credentials are
-- covered only when `allow_personal_credentials` is set (default false); otherwise a personal
-- pin on a covered item stops the stage with `pin_unauthorized`, as the run binding carries no
-- consent to a personal credential.
--
-- `covers` is the match rule over admitted items: a jsonb object. An empty object `{}` covers
-- every admitted item of the workspace; `{"lane": "..."}` covers one lane; `{"project_id":
-- "..."}` one project. The rule language is an open point of the build entry (narrowed here to
-- lane and project, both AND-ed); a wider rule is never written. An authorization is active
-- while `revoked_at` is null and (if set) `expires_at` is in the future.
CREATE TABLE sortyard.standing_start_authorization (
    id text PRIMARY KEY CHECK (id ~ '^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$'),
    workspace_id text NOT NULL REFERENCES sortyard.workspace (id),
    -- The human who requested it (owner or admin), recorded for audit. Always the same human as
    -- principal_id: an authorization never names another principal than its creator.
    created_by text NOT NULL REFERENCES sortyard.principal (id),
    -- The named principal dispatch is authorized for, and the acting identity (if any) the run
    -- acts through. The acting identity, when set, belongs to that principal.
    principal_id text NOT NULL REFERENCES sortyard.principal (id),
    acting_identity_id text REFERENCES sortyard.acting_identity (id),
    CHECK (created_by = principal_id),
    -- The effective rights the covered runs act with: the narrowing intersection of the
    -- principal's, the creating identity's and the named identity's rights at creation. Frozen
    -- here; re-checked against the principal's live rights before each transition (entry 7).
    rights text[] NOT NULL,
    -- The match rule over admitted items (see above); an empty object covers every item.
    covers jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(covers) = 'object'),
    -- Whether a covered run may resolve to the principal's personal credential (default no).
    allow_personal_credentials boolean NOT NULL DEFAULT false,
    expires_at timestamptz,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX standing_authorization_active ON sortyard.standing_start_authorization
    (workspace_id, principal_id) WHERE revoked_at IS NULL;

-- The run-binding additions for entry 7's enforcement.
--
-- authorization_id: the covering standing authorization a dispatched unattended run was bound
-- under (SY-DEC-028 (4).2). Null for a run a person started directly, and for a legacy run.
-- The run re-reads it before each automatic transition.
ALTER TABLE sortyard.run_binding
    ADD COLUMN authorization_id text REFERENCES sortyard.standing_start_authorization (id);

-- enforced: the legacy boundary (the open point shared with entries 4 and 5). Enforcement of
-- run binding — holding a run whose identity was revoked or narrowed, refusing a machine action
-- with no binding — applies only on runs created once enforcement is live, which are written
-- `enforced = true`. A run that was queued or in flight when enforcement started (every run
-- created before this migration, and every run `record_stage_run` binds without the enforcement
-- flag) stays `enforced = false` and is grandfathered: it is never held or refused, so merging
-- enforcement does not halt the queued, in-flight or legacy runs that have no binding under the
-- old rules. Every row that exists when this migration lands is `false` by the default; a new
-- transition on such a run inherits `false` (`inherit_run` copies the followed run's flag).
ALTER TABLE sortyard.run_binding
    ADD COLUMN enforced boolean NOT NULL DEFAULT false;

-- allow_personal: whether the run's binding carries consent to a personal credential. A run a
-- person started directly carries consent (true); a run dispatched under a standing
-- authorization carries the authorization's `allow_personal_credentials`; a legacy run keeps
-- the old behaviour (true: personal resolution was never gated before enforcement). Null means
-- "not recorded" (every pre-0034 row), read as consent, so no legacy run loses its personal
-- credential.
ALTER TABLE sortyard.run_binding ADD COLUMN allow_personal boolean;
