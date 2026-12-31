# Operators and signing in

## First operator

A new deployment has no workspace, no project and no operator, and the API takes no call
without an operator's token. `sortyard-api --bootstrap FILE` makes them from a declaration
file, and `--issue-operator-token` then prints a token for a binding the file declares.

The declaration is TOML: one workspace, with its projects, operators and role bindings. Each
entry is the object as its schema in [`spec/`](../spec/) defines it (`workspace`, `project`,
`operator`, `role-binding`), without `workspace_id`. It holds no credential.

```toml
[workspace]
id = "ws-acme"
name = "Acme"
# installation_id: leave it out for the deployment's own installation: its id is the API
# service's SORTYARD_INSTALLATION_ID (default inst-sortyard), and it is created as a provisional
# record if there is none.

[[projects]]
id = "proj-app"
name = "App"
archetype = { id = "arch-saas-product", version = "1.0.0" }
repos = []
tracker = { kind = "internal" }
state = "active"

[[operators]]
id = "op-first"
subject = "oidc|first"        # the OIDC subject this operator will sign in as
display_name = "First operator"
state = "active"

[[role_bindings]]
id = "rb-first-admin"
principal = { kind = "operator", id = "op-first" }
role = "admin"                # admin, operator, viewer or filer
scope = { kind = "workspace" } # or { kind = "project", ref = "proj-app" }
```

```sh
# 1. Create what the file declares (FILE, or - for standard input; a Job can mount the file).
kubectl exec -i deployment/sortyard-api -- sortyard-api --bootstrap - < bootstrap.toml
# 2. A token for a declared binding. An operator token is a break-glass credential, so
#    --on-behalf-of (the accountable human it is issued for) is required (SY-DEC-028 (4).3).
kubectl exec deployment/sortyard-api -- \
  sortyard-api --issue-operator-token rb-first-admin --on-behalf-of "First operator"
```

What the command does:

- It validates every entry as the API validates a request body (the generated model and the
  full JSON Schema), and checks that a binding's operator and a project scope's project are
  declared or already in the workspace.
- It creates what is missing, in one transaction, and prints one line for each object:
  `created <kind> <id>` or `unchanged <kind> <id>`. A created role binding's line also says
  what it grants: `created role_binding rb-first-admin (admin for operator op-first, scope
  workspace)`. It prints no credential and issues none.
- Running it again with the same file changes nothing. Add a project or an operator to the
  file and run it again: only the new objects are created.
- An object that exists with different content is **refused and named, never overwritten**
  (so is an invalid entry). A refused run writes nothing at all and exits 1. To change an
  existing object, use the API. A workspace made by the former shadow conductor (removed,
  SY-DEC-027) has its id as its name: declare that name. A file that leaves `installation_id` out is the same
  declaration only under the same `SORTYARD_INSTALLATION_ID`: run under another value, it
  differs from the stored workspace and is refused.
- The file declares operators and their bindings (`admin`, `operator`, `viewer`, `filer`). An
  `agent-service-account` binding is refused here: an admin grants those through the API.
- `--bootstrap` and `--issue-operator-token` are separate runs; giving both, or an empty
  value, is a usage error (exit 2).
- Each object it creates is in the AuditLog (channel `system`) and the ledger, with the actor
  `system/bootstrap`.

[`replica/bootstrap.toml`](../replica/bootstrap.toml) is the file the local replica uses.

## Signing in to the console

People sign in through the installation's identity provider (`src/sortyard/api/signin.py`,
SY-DEC-028 (1)): the console's "Sign in with <provider>" posts to `/v1/auth/start`, the API
runs the authorization-code flow with PKCE through the configured auth adapter, requires a
second factor asserted for that sign-in, and keeps the session as an HttpOnly, SameSite=Strict
cookie. A session ends 24 hours after a console window was last open. The person must be a
member of the workspace (`sortyard.principals`); an owner or admin
acts as `admin`, `role=member` as `operator`, a viewer as `viewer`. Pasting an operator token
stays, behind the console's break-glass link, for machines and break-glass.

Turn it on with the chart's `kernel.auth` values (the API's `SORTYARD_AUTH_*` settings):

```yaml
kernel:
  auth:
    publicUrl: https://sortyard.example.com   # the redirect URI is this + /v1/auth/callback
    workspace: ws-acme
    oidc:
      issuer: https://accounts.google.com
      existingSecret: sortyard-auth-oidc      # keys client-id and client-secret
      evidence: '{"rule": "amr_mfa", "provider": "google", "source": "https://developers.google.com/identity/siwg/security-bundle"}'
      claims: '{"id_token": {"amr": {"essential": true}}}'
```

The comment Sortyard keeps on each reviewed pull request links to the item's page in the console:
at `kernel.consoleUrl`, which needs no identity provider; left empty, at `publicUrl`; with neither,
at the port-forward of the [install guide](install.md#open-the-console)
(`http://127.0.0.1:8080`). That comment holds counts, states and commit ids, never a word of a
finding. A project's is turned off in the lane file: `review-comment-off = ["<project id>"]`.

There is no default evidence rule, and none that accepts a sign-in without a second factor
unless the deployer says so. Google sends `amr` only when "Authentication strength claims" is
enabled for the client (Google Auth Platform, Settings, Advanced; the app must be in production
and verified) and requested (`claims` above); `amr` must contain `mfa`. Until the app is
verified, the rule may carry an explicit waiver with its reason, `"accept_without_second_factor":
"<reason>"`: a sign-in whose token evidences no second factor is then accepted and its session
recorded as having none (`principal_session.second_factor_asserted` false,
`second_factor_waiver` the reason). Invites still need a second factor. Remove the key to
restore strict mode; sessions begun under the waiver can then be found by that column and
revoked. While the Secret is missing the API runs with
browser sign-in off; a configuration that is present but wrong stops the API.

The first owner of a workspace (it has none yet) is declared by the operator and claims it by
signing in:

```sh
kubectl exec deployment/sortyard-api -- sortyard-api --declare-owner ws-acme \
  --issuer https://accounts.google.com --email owner@example.com   # or --subject
```

The declaration lives 24 hours by default (`--claim-ttl`, at most 7 days). The owner just
presses "Sign in with ..." on the console: a sign-in from that issuer carrying that email as
verified (or being that subject) claims the workspace, while it still has no owner. Anyone
else who signs in meanwhile gets nothing and is told the workspace is waiting for its owner
(not which account). The command also prints a single-use claim code. It is optional: "I have
an owner claim code" on the sign-in screen presents it with the same match, and five
presentations by another account spend it. Further people join by invite.
