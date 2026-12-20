# GitHub REST API: the vendored fragment

`fragment.json` is cut from GitHub's published OpenAPI description of its REST API. The fake
GitHub (`tests/fake_github.py`) and the HTTP client (`src/sortyard/lane/github.py`) are both
held to it by `tests/test_github_contract.py`.

- Source: <https://github.com/github/rest-api-description>
- File: `descriptions/api.github.com/api.github.com.json`
- Commit: `c9c95fe34ced05fe076001f5c55704742bc8e7f8` (read 2026-11-23)
- Description version: `1.1.4` (OpenAPI 3.0.3); the client sends `X-GitHub-Api-Version: 2022-11-28`

What is kept: for each operation the port calls and each read the red-main observer makes
(`src/sortyard/services/red_main.py`; the `OPERATIONS` list in `extract.py`), its
parameters, its request body schema and its response schemas, and every component schema those
refer to. Schemas are as published, except that descriptions and examples are dropped.

To refresh, download the file at a newer commit and run:

```sh
python tests/contracts/github/extract.py api.github.com.json <commit>
```

Then update the commit above. The five operations only the release queue's port called were
removed with it (SY-DEC-027) by dropping them and every component schema no other operation
refers to, which is what `extract.py` now cuts. A port call to a new endpoint needs its operation added to
`OPERATIONS` first: the fake refuses a call the fragment does not document.

`DELETE /installation/token` (`apps/revoke-installation-access-token`: no parameters, no body,
204 with no content) was added to the fragment by hand, as the description publishes it, for the
revocation of an earlier stay's tokens (plan item X2); a refresh cuts it with the others.

`POST /repos/{owner}/{repo}/actions/jobs/{job_id}/rerun` (`actions/re-run-job-for-workflow-run`:
an optional body with `enable_debug_logging`, 201 with an empty object, 403 when GitHub will not
re-run the job) was added by hand from the same description, for the CI adapter's re-run of a
cancelled check run (`rerun_job`, sy-hiccups-cancelled-rerun); it is in `OPERATIONS`, so a
refresh keeps it.

`GET /repos/{owner}/{repo}/actions/runs/{run_id}` (`actions/get-workflow-run`: the path
parameters and the optional `exclude_pull_requests`, 200 with a `workflow-run`) was added by hand
from the same description, for the evidence of a failed attempt (`CheckOutput.attempt`,
sy-hiccups-infra-steps: the workflow run a job names, read directly); it is in `OPERATIONS`, so a
refresh keeps it.

`GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt_number}/jobs`
(`actions/list-jobs-for-workflow-run-attempt`: the path parameters, `per_page` and `page`, 200
with `total_count` and `jobs`) was added by hand from the same description, for the read of a
failed check's sibling jobs when its own log names no failing test (`CheckOutput.failed_output`,
sy-ci-read-jobs-behind-aggregate-check: an aggregate job such as `API CI result`); it is in
`OPERATIONS`, so a refresh keeps it.

`GET /repos/{owner}/{repo}/issues/{issue_number}/comments` (`issues/list-comments`: the path
parameters and the optional `since`, `per_page` and `page`, 200 with an array of `issue-comment`,
404 and 410 with the basic error) was added by hand from the same description, for the lane's
look at which scope growth an item's pull request already carries as a comment
(`PushAdapter.note_growth`, sy-scope-growth-record-not-hold); it is in `OPERATIONS`, so a
refresh keeps it.
