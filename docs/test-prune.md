# Test prune (I103)

I103: a test earns its place by checking a behaviour or contract the product promises. Tests that
repeat another test, check implementation details, wait on real sleeps or timers, or re-test the
framework are deleted or rewritten. Smaller first, then parallel. Target: the CI `test` job in
about 3 minutes.

## Numbers

| | Before (main, c812290) | After (this PR) |
|---|---|---|
| CI `test` job wall time | 12m15s | 2m52s |
| pytest (`tests/`) | 11m02s (662 s), serial | 1m36s (95.9 s), 4 workers |
| Tests collected (`tests/`) | 1,078 | 890 |

The after column is CI run 47213390658 (head e54d3de).

## Deleted

One line per deleted test id: why it goes, and what still proves the behaviour.

- tests/test_api.py::test_fake_postgres_answers_an_ssl_request_split_across_segments: tests the test's own fake Postgres, not the product; it also slept 10 ms per byte.
- tests/test_api.py::test_recv_exactly_reports_early_eof: tests a helper of that test fake, not the product.
- tests/test_api_contract.py::test_roles_outside_the_matrix_are_forbidden[*] (73 cases): replaced by one test of the same name that sweeps every operation on one server. Each case started its own API server and database for one check. The sweep calls one operator role and one agent role outside each operation's roles. The refusal is one check against the operation's role set, and test_every_routed_operation_is_the_spec_operation holds that set equal to the spec's.
- tests/test_api_contract.py::test_unauthenticated_calls_are_refused[*] (73 cases): replaced by one test of the same name that sweeps every operation on one server and asserts the same 401 and response schema.
- tests/test_api_permissions.py::test_build_worker_can_do_nothing_else[*] (8 cases): repeats the contract matrix (test_api_contract.py) for one role; the router's roles per operation are held equal to the spec's.
- tests/test_api_permissions.py::test_sensor_can_do_nothing_else[*] (5 cases): same, for the sensor role.
- tests/test_api_permissions.py::test_grooming_agent_never_claims_or_merges[*] (5 cases): same, for the grooming-agent role.
- tests/test_api_permissions.py::test_conductor_cannot_create_tasks_edit_lanes_or_answer[*] (4 cases): same, for the conductor role.
- tests/test_api_permissions.py::test_no_token_is_unauthorized: repeats test_api_contract.py::test_unauthenticated_calls_are_refused (401 with the problem body on every operation) and test_api_auth.py (an unknown token is 401).
- tests/test_api_permissions.py::test_only_admins_issue_tokens: repeats the contract matrix for issueToken, whose roles are admin only.
- tests/test_chart.py::test_chart_lints: runs the same `helm lint --strict charts/sortyard` as the CI step "Helm chart lint".
- tests/test_claude_signin.py::test_without_a_sign_in_image_start_answers_503: folded into test_api_credentials.py::test_a_store_that_cannot_be_opened_answers_503, on the server that test already starts.
- tests/test_codex_signin.py::test_without_a_credential_store_the_operations_answer_503: folded into test_api_credentials.py::test_a_store_that_cannot_be_opened_answers_503 (same server, same 503 and reason code).
- tests/test_codex_signin.py::test_without_a_credential_workspace_the_operations_answer_503: folded into test_api_credentials.py::test_without_a_credential_workspace_every_operation_answers_503.
- tests/test_console_static.py::test_v1_still_needs_token: repeats the API's authentication tests (test_api_contract.py, test_api_auth.py) through the console's static server.
- tests/test_lane_github.py::test_the_observation_stays_under_its_cap_with_long_check_names: its cases (70-character names, five large outputs) moved into test_five_entries_whatever_the_names_and_the_conclusion_whole, which already checked the same cap with long names.
- tests/test_lane_runtime.py::test_a_pull_request_closed_unmerged_while_checking_is_reopened_or_answered_on_the_next_pass: its first half (closed while checking, opened again on the next pass) is the first half of test_a_pull_request_closed_unmerged_again_after_it_was_opened_again_is_answered_with_a_finding, whose docstring now carries the SY-V3-CLOSED-PULL acceptance. The item merging from a reopened pull request is test_a_pull_request_closed_unmerged_during_review_is_opened_again_when_merging_starts.
- tests/test_license.py::test_distribution_publishes_fsl_metadata_and_all_licence_files[sdist|wheel]: with the four below, now one test (test_the_sdist_and_the_wheel_built_from_it_publish_the_fsl_terms_and_licence_files) that builds once and makes every check on both distributions. Before, each parallel worker built the sdist and the wheel again.
- tests/test_license.py::test_license_md_is_the_exact_fsl_text[sdist|wheel]: same; the check is unchanged inside the one test.
- tests/test_license.py::test_notice_states_licence_conversion_spec_exception_and_earlier_versions[sdist|wheel]: same.
- tests/test_license.py::test_published_readme_carries_notice_and_says_source_available[sdist|wheel]: same.
- tests/test_license.py::test_distribution_preserves_the_apache_licence_for_spec_and_future_use[sdist|wheel]: same.
- tests/test_preflight.py::test_items_that_fail_the_same_need_at_the_same_time_share_one_gap_item: repeats test_a_second_item_with_the_same_failed_need_links_to_the_open_gap_item; the concurrent case is proven against the real registry in test_kernel_store.py::test_a_need_has_one_open_gap_item_however_many_ask_at_once.
- tests/test_preflight.py::test_concurrent_opens_for_one_need_make_one_gap_item: tested the in-memory test registry (tests/gap_registry.py), not the product; the Postgres registry's concurrency is test_kernel_store.py::test_a_need_has_one_open_gap_item_however_many_ask_at_once.
- tests/test_worker_entry.py::test_any_agent_command_given_as_configuration_runs: every worker test already runs the agent as the argv the brief carries (tests/worker_harness.py agent_command), and test_worker_entry.py checks the brief arrives on stdin.

## Rewritten (kept, without the real wait or the repeated work)

- CI: the container image builds in the background from the start of the job, while the other checks run; "Container image build" waits for it and fails on its failure. The migrated template database is made once (tests/conftest.py) before the parallel workers start, instead of by each worker's first database test at the same time.

- Every test HTTP server (fake GitHub, fake Postgres, console static, the API harness, and others) serves with a 10 ms poll: `shutdown()` waited out the default 0.5 s poll for every server a test stopped.
- tests/api_harness.py: the API service's connections are kept open between requests (no handler keeps session state).
- tests/fake_github.py: one parsed copy of GitHub's API description per process, and one validator per schema.
- tests/test_lane_github.py: the 514-check worlds give large outputs only to the first five checks (the only ones read); the random cap test runs 40 rounds, the three worst cases first, instead of 300.
- tests/test_chart.py: renders are read with libyaml; the engine-wait and schema-wait give-up tests use a 0 s limit instead of sleeping through a 2 s retry.
- tests/test_migrations.py: tests of a second migrate start from the migrated template copy; the section 3 round trip uses one session. The clean install still migrates an empty database.
- tests/test_exit_report.py, tests/kernel_db.py: setup writes reuse one connection.
- tests/test_api_permissions.py: the renewal-against-disable race waits until Postgres shows the renewal blocked on the disabling transaction's lock, instead of a fixed 1 s join.
- tests/test_worker_entry.py: the capacity-reset and unreadable-review-answer forms are checked against the function the entry point reads them with; the end-to-end path runs the real entry point once each.
- tests/runtime_harness.py: `drive` no longer sleeps 20 ms between passes; each pass already waits on the service and the outside world.
- tests/test_item_workflow.py: the frozen tables' 24 h wait is cut to 1 s, not 3 s (the engine's development server runs on the wall clock).
- tests/test_scheduler.py: the freed-slot test checks one freed slot under a race of asks (the one-at-a-time drain is the link-order test's); the queue and race tests use 5 items and 3 rounds instead of 8 items and 10 rounds; the wait that shows the second admission blocked is 0.5 s, not 2 s.

## Flaky tests

- tests/test_lane_runtime.py::test_a_withdrawn_item_frees_its_slot_while_its_cleanup_is_refused (hung about 250 s in 1 of 4 runs): a race in the test. It waited until the ledger showed both items `fixing`, then refused Job deletes. The fix Job's launch runs after that record and first deletes the item's earlier Jobs. When the refusal landed first, the launch failed and was retried by the engine, and the withdrawal waited behind that owner step until the test's 240 s deadline. The test now waits until each item's fix Job is launched (fix_launched) before refusing deletes. test_a_job_delete_refused_past_the_limit_writes_one_escalation_event_and_frees_the_slot had the same race and waits the same way. Kept: it is the acceptance of a withdrawn item freeing its slot while its cleanup is refused. Product note, not changed here: a withdrawal sent while an owner step is retrying waits for that step to end or reach its limit.
- console src/catalog/table.test.tsx, "show more rows reaches rows past the cap, even when all tie": it renders 501 rows in jsdom, which can pass vitest's 5 s default on a loaded runner. No timer is involved, so the two tests at the 500-row cap get a 30 s budget. (src/catalog/chart.test.tsx is not on main.)
