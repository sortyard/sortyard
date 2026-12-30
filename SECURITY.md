# Security Policy

## Reporting a vulnerability

Report vulnerabilities privately, not in a public issue or pull request.

- Preferred: GitHub private vulnerability reporting. Open the repository's **Security** tab and
  choose **Report a vulnerability**. This keeps the report private to the maintainer until a fix
  is out.
- By email: security@sortyard.ai. [maintainer: confirm this inbox exists before launch]

Include what you found, how to reproduce it, the version or commit, and the impact as you see it.
If you have a fix in mind, say so, but a report is enough.

## Response

The maintainer acknowledges a report within 3 business days and tells you whether it is accepted,
needs more information, or is out of scope. Fixes land as normal gated items: a change with a test
that fails on the base, merged behind the one required `test` check, then built and rolled out on
the next merge. You will be told when a fix is merged.

## What is in scope

Sortyard as it is in this repository: the API service and its permission matrix, token and
session handling, the credential custody in `src/sortyard/secrets/`, the worker sandbox and the
review-answer attestation ([What an agent command may rely on](docs/worker-image.md#what-an-agent-command-may-rely-on)), the
Helm chart's posture, and the published service and worker images.

Out of scope: a vulnerability in a third-party dependency belongs upstream (tell us if Sortyard
mishandles it); a problem that needs an operator to run a deliberately insecure configuration the
docs warn against; and a model agent being persuaded by content under review, which the design
treats as a finding, not a breach of the worker ([Worker image](docs/worker-image.md)).

## Custody

Sortyard is self-hosted. An operator runs it on their own cluster and holds their own
credentials, tokens and audit records; the project ships no hosted service and holds none of your
secrets. Reports about a specific deployment go to whoever runs it, not here. A report here is
about the code.
