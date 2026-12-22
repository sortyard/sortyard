# Sortyard API permission matrix (design §7)

Which roles may invoke each operation of `openapi.json`. The source of truth is each
operation's `x-sortyard-roles` (and its alternative `security` requirements); this table is a
readable summary of it, held to the spec by `spec/test_openapi.py`
(`test_matrix_document_matches_the_spec`). Status is `implemented` for an operation the API service routes
(`src/sortyard/api/permissions.py`) and `design` for one the spec declares but nothing serves yet
(`x-sortyard-status: design`; SY-DEC-036 item 11). Human roles (`admin`, `operator`, `viewer`, `filer`) authenticate
with an operator session; agent roles (`conductor`, `build-worker`, `sensor`, `grooming-agent`, `notifier`)
with a service-account token, and their operations are MCP tools. `invitee` is a person
redeeming an invite (`acceptInvite` only), who holds no RoleBinding yet: they authenticate with
a sign-in assertion carrying a verified second factor (`inviteeAssertion`), and the invite's
code is their other credential. No role may both create and claim tasks (§7). Narrower rules the table cannot show are the handlers': an operator's
`removeCredential` reaches a subscription (`byos`) credential only, never an API key (SY-DEC-033).

| Operation | Method | Path | Status | MCP tool | admin | operator | viewer | filer | conductor | build-worker | sensor | grooming-agent | notifier | invitee |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `getInstallation` | GET | `/v1/installation` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `updateInstallation` | PATCH | `/v1/installation` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `getDeploymentConfig` | GET | `/v1/deployment-config` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getSession` | GET | `/v1/session` | implemented | `get_session` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |  |
| `renewSession` | POST | `/v1/session/renew` | implemented |  |  |  |  | ✓ |  |  |  |  |  |  |
| `listWorkspaces` | GET | `/v1/workspaces` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `createWorkspace` | POST | `/v1/workspaces` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `getWorkspace` | GET | `/v1/workspaces/{workspace_id}` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `updateWorkspace` | PATCH | `/v1/workspaces/{workspace_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listProjects` | GET | `/v1/workspaces/{workspace_id}/projects` | design | `list_projects` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `createProject` | POST | `/v1/workspaces/{workspace_id}/projects` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getProject` | GET | `/v1/workspaces/{workspace_id}/projects/{project_id}` | design | `get_project` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `updateProject` | PATCH | `/v1/workspaces/{workspace_id}/projects/{project_id}` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `transitionProject` | POST | `/v1/workspaces/{workspace_id}/projects/{project_id}/transition` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `upgradeProjectArchetype` | POST | `/v1/workspaces/{workspace_id}/projects/{project_id}/archetype-upgrade` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listRepos` | GET | `/v1/workspaces/{workspace_id}/repos` | design | `list_repos` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `createRepo` | POST | `/v1/workspaces/{workspace_id}/repos` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getRepo` | GET | `/v1/workspaces/{workspace_id}/repos/{repo_id}` | design | `get_repo` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `updateRepo` | PATCH | `/v1/workspaces/{workspace_id}/repos/{repo_id}` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `deleteRepo` | DELETE | `/v1/workspaces/{workspace_id}/repos/{repo_id}` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listTasks` | GET | `/v1/workspaces/{workspace_id}/tasks` | implemented | `list_tasks` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `createTask` | POST | `/v1/workspaces/{workspace_id}/tasks` | implemented | `create_task` | ✓ | ✓ |  |  |  |  | ✓ | ✓ |  |  |
| `getTask` | GET | `/v1/workspaces/{workspace_id}/tasks/{task_id}` | implemented | `get_task` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `updateTask` | PATCH | `/v1/workspaces/{workspace_id}/tasks/{task_id}` | implemented | `update_task` | ✓ | ✓ |  |  |  |  |  | ✓ |  |  |
| `markTaskReady` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/ready` | implemented | `mark_task_ready` | ✓ | ✓ |  |  |  |  |  | ✓ |  |  |
| `claimTask` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/claim` | implemented | `claim_task` |  |  |  |  | ✓ |  |  |  |  |  |
| `advanceTask` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/advance` | implemented | `advance_task` |  |  |  |  | ✓ |  |  |  |  |  |
| `handBackTask` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/hand-back` | implemented | `hand_back_task` |  |  |  |  | ✓ |  |  |  |  |  |
| `blockTask` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/block` | implemented | `block_task` | ✓ | ✓ |  |  | ✓ |  |  | ✓ |  |  |
| `unblockTask` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/unblock` | implemented | `unblock_task` | ✓ | ✓ |  |  | ✓ |  |  | ✓ |  |  |
| `cancelTask` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/cancel` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `requeueTask` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/requeue` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `resequenceTask` | POST | `/v1/workspaces/{workspace_id}/tasks/{task_id}/sequence` | design | `resequence_task` | ✓ | ✓ |  |  |  |  |  | ✓ |  |  |
| `listTaskDecisionLog` | GET | `/v1/workspaces/{workspace_id}/tasks/{task_id}/decision-log` | implemented | `list_task_decision_log` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listMilestones` | GET | `/v1/workspaces/{workspace_id}/milestones` | design | `list_milestones` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `createMilestone` | POST | `/v1/workspaces/{workspace_id}/milestones` | design | `create_milestone` | ✓ | ✓ |  |  |  |  |  | ✓ |  |  |
| `getMilestone` | GET | `/v1/workspaces/{workspace_id}/milestones/{milestone_id}` | design | `get_milestone` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `updateMilestone` | PATCH | `/v1/workspaces/{workspace_id}/milestones/{milestone_id}` | design | `update_milestone` | ✓ | ✓ |  |  |  |  |  | ✓ |  |  |
| `resequenceMilestone` | POST | `/v1/workspaces/{workspace_id}/milestones/{milestone_id}/sequence` | design | `resequence_milestone` | ✓ | ✓ |  |  |  |  |  | ✓ |  |  |
| `listSequenceChanges` | GET | `/v1/workspaces/{workspace_id}/sequence-changes` | design | `list_sequence_changes` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `getSequenceChange` | GET | `/v1/workspaces/{workspace_id}/sequence-changes/{sequence_change_id}` | design | `get_sequence_change` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listDecisions` | GET | `/v1/workspaces/{workspace_id}/decisions` | implemented | `list_decisions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createDecision` | POST | `/v1/workspaces/{workspace_id}/decisions` | implemented | `create_decision` | ✓ | ✓ |  |  | ✓ |  |  |  |  |  |
| `getDecision` | GET | `/v1/workspaces/{workspace_id}/decisions/{decision_id}` | implemented | `get_decision` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `answerDecision` | POST | `/v1/workspaces/{workspace_id}/decisions/{decision_id}/answer` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `applyDecisionDefault` | POST | `/v1/workspaces/{workspace_id}/decisions/{decision_id}/apply-default` | design | `apply_decision_default` |  |  |  |  | ✓ |  |  |  |  |  |
| `listChains` | GET | `/v1/workspaces/{workspace_id}/chains` | design | `list_chains` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `getChain` | GET | `/v1/workspaces/{workspace_id}/chains/{chain_id}` | design | `get_chain` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `advanceChain` | POST | `/v1/workspaces/{workspace_id}/chains/{chain_id}/advance` | design | `advance_chain` |  |  |  |  | ✓ |  |  |  |  |  |
| `requeueChain` | POST | `/v1/workspaces/{workspace_id}/chains/{chain_id}/requeue` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `cancelChain` | POST | `/v1/workspaces/{workspace_id}/chains/{chain_id}/cancel` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listStageRuns` | GET | `/v1/workspaces/{workspace_id}/stage-runs` | design | `list_stage_runs` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createStageRun` | POST | `/v1/workspaces/{workspace_id}/stage-runs` | design | `create_stage_run` |  |  |  |  | ✓ |  |  |  |  |  |
| `getStageRun` | GET | `/v1/workspaces/{workspace_id}/stage-runs/{stage_run_id}` | design | `get_stage_run` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `getStageRunContextPacket` | GET | `/v1/workspaces/{workspace_id}/stage-runs/{stage_run_id}/context-packet` | implemented | `claim_context_packet` | ✓ | ✓ | ✓ |  | ✓ | ✓ |  |  |  |  |
| `submitStageRunResult` | POST | `/v1/workspaces/{workspace_id}/stage-runs/{stage_run_id}/result` | implemented | `submit_stage_result` |  |  |  |  |  | ✓ |  |  |  |  |
| `listEscalations` | GET | `/v1/workspaces/{workspace_id}/escalations` | design | `list_escalations` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createEscalation` | POST | `/v1/workspaces/{workspace_id}/escalations` | design | `create_escalation` |  |  |  |  | ✓ |  |  |  |  |  |
| `getEscalation` | GET | `/v1/workspaces/{workspace_id}/escalations/{escalation_id}` | design | `get_escalation` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `recordEscalationRepairAttempt` | POST | `/v1/workspaces/{workspace_id}/escalations/{escalation_id}/repair-attempts` | design | `record_escalation_repair_attempt` |  |  |  |  | ✓ |  |  |  |  |  |
| `resolveEscalation` | POST | `/v1/workspaces/{workspace_id}/escalations/{escalation_id}/resolve` | design | `resolve_escalation` | ✓ | ✓ |  |  | ✓ |  |  |  |  |  |
| `listExecutionBindings` | GET | `/v1/workspaces/{workspace_id}/execution-bindings` | design | `list_execution_bindings` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createExecutionBinding` | POST | `/v1/workspaces/{workspace_id}/execution-bindings` | design | `create_execution_binding` |  |  |  |  | ✓ |  |  |  |  |  |
| `getExecutionBinding` | GET | `/v1/workspaces/{workspace_id}/execution-bindings/{execution_binding_id}` | design | `get_execution_binding` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listGroomingPasses` | GET | `/v1/workspaces/{workspace_id}/grooming-passes` | design | `list_grooming_passes` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `createGroomingPass` | POST | `/v1/workspaces/{workspace_id}/grooming-passes` | design | `create_grooming_pass` | ✓ | ✓ |  |  | ✓ |  |  |  |  |  |
| `getGroomingPass` | GET | `/v1/workspaces/{workspace_id}/grooming-passes/{grooming_pass_id}` | design | `get_grooming_pass` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `submitGroomingPassResult` | POST | `/v1/workspaces/{workspace_id}/grooming-passes/{grooming_pass_id}/result` | design | `submit_grooming_pass_result` |  |  |  |  |  |  |  | ✓ |  |  |
| `listSelfHeals` | GET | `/v1/workspaces/{workspace_id}/self-heals` | design | `list_self_heals` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createSelfHeal` | POST | `/v1/workspaces/{workspace_id}/self-heals` | design | `create_self_heal` |  |  |  |  | ✓ |  |  |  |  |  |
| `getSelfHeal` | GET | `/v1/workspaces/{workspace_id}/self-heals/{self_heal_id}` | design | `get_self_heal` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `updateSelfHeal` | PATCH | `/v1/workspaces/{workspace_id}/self-heals/{self_heal_id}` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listAlerts` | GET | `/v1/workspaces/{workspace_id}/alerts` | design | `list_alerts` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `createAlert` | POST | `/v1/workspaces/{workspace_id}/alerts` | implemented | `file_finding` |  |  |  |  | ✓ |  | ✓ |  |  |  |
| `getAlert` | GET | `/v1/workspaces/{workspace_id}/alerts/{alert_id}` | design | `get_alert` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `updateAlert` | PATCH | `/v1/workspaces/{workspace_id}/alerts/{alert_id}` | design | `update_alert` | ✓ | ✓ |  |  |  |  |  | ✓ |  |  |
| `acknowledgeAlert` | POST | `/v1/workspaces/{workspace_id}/alerts/{alert_id}/acknowledge` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `resolveAlert` | POST | `/v1/workspaces/{workspace_id}/alerts/{alert_id}/resolve` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listEvalRuns` | GET | `/v1/workspaces/{workspace_id}/eval-runs` | implemented | `list_eval_runs` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `getEvalRun` | GET | `/v1/workspaces/{workspace_id}/eval-runs/{eval_run_id}` | implemented | `get_eval_run` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createEvalRun` | POST | `/v1/workspaces/{workspace_id}/evals/{eval_id}/runs` | implemented | `run_eval` | ✓ | ✓ |  |  | ✓ |  |  |  |  |  |
| `listThroughputWindows` | GET | `/v1/workspaces/{workspace_id}/throughput-windows` | design | `list_throughput_windows` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `getThroughputWindow` | GET | `/v1/workspaces/{workspace_id}/throughput-windows/{throughput_window_id}` | design | `get_throughput_window` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listEvents` | GET | `/v1/workspaces/{workspace_id}/events` | implemented | `list_events` | ✓ | ✓ | ✓ |  | ✓ |  |  |  | ✓ |  |
| `streamEvents` | GET | `/v1/workspaces/{workspace_id}/events/stream` | implemented | `stream_events` | ✓ | ✓ | ✓ |  | ✓ |  |  |  | ✓ |  |
| `getEvent` | GET | `/v1/workspaces/{workspace_id}/events/{seq}` | design | `get_event` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listDecisionLog` | GET | `/v1/workspaces/{workspace_id}/decision-log` | implemented | `read_decision_log` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `getDecisionLogEntry` | GET | `/v1/workspaces/{workspace_id}/decision-log/{decision_log_id}` | implemented | `get_decision_log_entry` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `getPickupPreview` | GET | `/v1/workspaces/{workspace_id}/pickup-preview` | implemented | `get_pickup_preview` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listAuditLog` | GET | `/v1/workspaces/{workspace_id}/audit-log` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getAuditLogEntry` | GET | `/v1/workspaces/{workspace_id}/audit-log/{audit_log_id}` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `listMirrors` | GET | `/v1/workspaces/{workspace_id}/mirrors` | design | `list_mirrors` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `getMirror` | GET | `/v1/workspaces/{workspace_id}/mirrors/{mirror_id}` | design | `get_mirror` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `refreshMirror` | POST | `/v1/workspaces/{workspace_id}/mirrors/{mirror_id}/refresh` | design | `refresh_mirror` | ✓ | ✓ |  |  | ✓ |  |  |  |  |  |
| `listArchetypes` | GET | `/v1/workspaces/{workspace_id}/archetypes` | design | `list_archetypes` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createArchetype` | POST | `/v1/workspaces/{workspace_id}/archetypes` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getArchetype` | GET | `/v1/workspaces/{workspace_id}/archetypes/{archetype_id}` | design | `get_archetype` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listArchetypeVersions` | GET | `/v1/workspaces/{workspace_id}/archetypes/{archetype_id}/versions` | design | `list_archetype_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `proposeArchetypeVersion` | POST | `/v1/workspaces/{workspace_id}/archetypes/{archetype_id}/versions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getArchetypeVersion` | GET | `/v1/workspaces/{workspace_id}/archetypes/{archetype_id}/versions/{version}` | design | `get_archetype_version` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listRoles` | GET | `/v1/workspaces/{workspace_id}/roles` | design | `list_roles` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createRole` | POST | `/v1/workspaces/{workspace_id}/roles` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getRole` | GET | `/v1/workspaces/{workspace_id}/roles/{role_id}` | design | `get_role` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listRoleVersions` | GET | `/v1/workspaces/{workspace_id}/roles/{role_id}/versions` | design | `list_role_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `proposeRoleVersion` | POST | `/v1/workspaces/{workspace_id}/roles/{role_id}/versions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getRoleVersion` | GET | `/v1/workspaces/{workspace_id}/roles/{role_id}/versions/{version}` | design | `get_role_version` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listPolicies` | GET | `/v1/workspaces/{workspace_id}/policies` | implemented | `list_policies` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createPolicy` | POST | `/v1/workspaces/{workspace_id}/policies` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getPolicy` | GET | `/v1/workspaces/{workspace_id}/policies/{policy_id}` | implemented | `get_policy` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listPolicyVersions` | GET | `/v1/workspaces/{workspace_id}/policies/{policy_id}/versions` | implemented | `list_policy_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `proposePolicyVersion` | POST | `/v1/workspaces/{workspace_id}/policies/{policy_id}/versions` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getPolicyVersion` | GET | `/v1/workspaces/{workspace_id}/policies/{policy_id}/versions/{version}` | implemented | `get_policy_version` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `simulatePolicy` | POST | `/v1/workspaces/{workspace_id}/policies/{policy_id}/simulate` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listPrioritizationPolicies` | GET | `/v1/workspaces/{workspace_id}/prioritization-policies` | implemented | `list_prioritization_policies` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `createPrioritizationPolicy` | POST | `/v1/workspaces/{workspace_id}/prioritization-policies` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getPrioritizationPolicy` | GET | `/v1/workspaces/{workspace_id}/prioritization-policies/{prioritization_policy_id}` | implemented | `get_prioritization_policy` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listPrioritizationPolicyVersions` | GET | `/v1/workspaces/{workspace_id}/prioritization-policies/{prioritization_policy_id}/versions` | implemented | `list_prioritization_policy_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `proposePrioritizationPolicyVersion` | POST | `/v1/workspaces/{workspace_id}/prioritization-policies/{prioritization_policy_id}/versions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getPrioritizationPolicyVersion` | GET | `/v1/workspaces/{workspace_id}/prioritization-policies/{prioritization_policy_id}/versions/{version}` | implemented | `get_prioritization_policy_version` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listSequencingPolicies` | GET | `/v1/workspaces/{workspace_id}/sequencing-policies` | implemented | `list_sequencing_policies` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `createSequencingPolicy` | POST | `/v1/workspaces/{workspace_id}/sequencing-policies` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getSequencingPolicy` | GET | `/v1/workspaces/{workspace_id}/sequencing-policies/{sequencing_policy_id}` | implemented | `get_sequencing_policy` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listSequencingPolicyVersions` | GET | `/v1/workspaces/{workspace_id}/sequencing-policies/{sequencing_policy_id}/versions` | implemented | `list_sequencing_policy_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `proposeSequencingPolicyVersion` | POST | `/v1/workspaces/{workspace_id}/sequencing-policies/{sequencing_policy_id}/versions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getSequencingPolicyVersion` | GET | `/v1/workspaces/{workspace_id}/sequencing-policies/{sequencing_policy_id}/versions/{version}` | implemented | `get_sequencing_policy_version` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listContextRecipes` | GET | `/v1/workspaces/{workspace_id}/context-recipes` | design | `list_context_recipes` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createContextRecipe` | POST | `/v1/workspaces/{workspace_id}/context-recipes` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getContextRecipe` | GET | `/v1/workspaces/{workspace_id}/context-recipes/{context_recipe_id}` | design | `get_context_recipe` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listContextRecipeVersions` | GET | `/v1/workspaces/{workspace_id}/context-recipes/{context_recipe_id}/versions` | design | `list_context_recipe_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `proposeContextRecipeVersion` | POST | `/v1/workspaces/{workspace_id}/context-recipes/{context_recipe_id}/versions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getContextRecipeVersion` | GET | `/v1/workspaces/{workspace_id}/context-recipes/{context_recipe_id}/versions/{version}` | design | `get_context_recipe_version` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `previewContextRecipe` | GET | `/v1/workspaces/{workspace_id}/context-recipes/{context_recipe_id}/preview` | design | `preview_context_recipe` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listAgents` | GET | `/v1/workspaces/{workspace_id}/agents` | design | `list_agents` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createAgent` | POST | `/v1/workspaces/{workspace_id}/agents` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getAgent` | GET | `/v1/workspaces/{workspace_id}/agents/{agent_id}` | design | `get_agent` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listAgentVersions` | GET | `/v1/workspaces/{workspace_id}/agents/{agent_id}/versions` | design | `list_agent_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `proposeAgentVersion` | POST | `/v1/workspaces/{workspace_id}/agents/{agent_id}/versions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getAgentVersion` | GET | `/v1/workspaces/{workspace_id}/agents/{agent_id}/versions/{version}` | design | `get_agent_version` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listExtensions` | GET | `/v1/workspaces/{workspace_id}/extensions` | design | `list_extensions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createExtension` | POST | `/v1/workspaces/{workspace_id}/extensions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getExtension` | GET | `/v1/workspaces/{workspace_id}/extensions/{extension_id}` | design | `get_extension` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listExtensionVersions` | GET | `/v1/workspaces/{workspace_id}/extensions/{extension_id}/versions` | design | `list_extension_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `proposeExtensionVersion` | POST | `/v1/workspaces/{workspace_id}/extensions/{extension_id}/versions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getExtensionVersion` | GET | `/v1/workspaces/{workspace_id}/extensions/{extension_id}/versions/{version}` | design | `get_extension_version` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `enableExtension` | POST | `/v1/workspaces/{workspace_id}/extensions/{extension_id}/enable` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `disableExtension` | POST | `/v1/workspaces/{workspace_id}/extensions/{extension_id}/disable` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listEvals` | GET | `/v1/workspaces/{workspace_id}/evals` | implemented | `list_evals` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createEval` | POST | `/v1/workspaces/{workspace_id}/evals` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getEval` | GET | `/v1/workspaces/{workspace_id}/evals/{eval_id}` | implemented | `get_eval` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listEvalVersions` | GET | `/v1/workspaces/{workspace_id}/evals/{eval_id}/versions` | implemented | `list_eval_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `proposeEvalVersion` | POST | `/v1/workspaces/{workspace_id}/evals/{eval_id}/versions` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getEvalVersion` | GET | `/v1/workspaces/{workspace_id}/evals/{eval_id}/versions/{version}` | implemented | `get_eval_version` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listScorecardBatteries` | GET | `/v1/workspaces/{workspace_id}/scorecard-batteries` | design | `list_scorecard_batteries` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createScorecardBattery` | POST | `/v1/workspaces/{workspace_id}/scorecard-batteries` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getScorecardBattery` | GET | `/v1/workspaces/{workspace_id}/scorecard-batteries/{scorecard_battery_id}` | design | `get_scorecard_battery` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listScorecardBatteryVersions` | GET | `/v1/workspaces/{workspace_id}/scorecard-batteries/{scorecard_battery_id}/versions` | design | `list_scorecard_battery_versions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `proposeScorecardBatteryVersion` | POST | `/v1/workspaces/{workspace_id}/scorecard-batteries/{scorecard_battery_id}/versions` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getScorecardBatteryVersion` | GET | `/v1/workspaces/{workspace_id}/scorecard-batteries/{scorecard_battery_id}/versions/{version}` | design | `get_scorecard_battery_version` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listLanes` | GET | `/v1/workspaces/{workspace_id}/lanes` | implemented | `list_lanes` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createLane` | POST | `/v1/workspaces/{workspace_id}/lanes` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getLane` | GET | `/v1/workspaces/{workspace_id}/lanes/{lane_id}` | implemented | `get_lane` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `updateLane` | PATCH | `/v1/workspaces/{workspace_id}/lanes/{lane_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `deleteLane` | DELETE | `/v1/workspaces/{workspace_id}/lanes/{lane_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getConductorConfig` | GET | `/v1/workspaces/{workspace_id}/conductor-config` | design | `get_conductor_config` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `updateConductorConfig` | PATCH | `/v1/workspaces/{workspace_id}/conductor-config` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listCredentialCustodies` | GET | `/v1/workspaces/{workspace_id}/credential-custodies` | design | `list_credential_custodies` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createCredentialCustody` | POST | `/v1/workspaces/{workspace_id}/credential-custodies` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `getCredentialCustody` | GET | `/v1/workspaces/{workspace_id}/credential-custodies/{credential_custody_id}` | design | `get_credential_custody` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `updateCredentialCustody` | PATCH | `/v1/workspaces/{workspace_id}/credential-custodies/{credential_custody_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `deleteCredentialCustody` | DELETE | `/v1/workspaces/{workspace_id}/credential-custodies/{credential_custody_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listIntegrators` | GET | `/v1/workspaces/{workspace_id}/integrators` | design | `list_integrators` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createIntegrator` | POST | `/v1/workspaces/{workspace_id}/integrators` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `getIntegrator` | GET | `/v1/workspaces/{workspace_id}/integrators/{integrator_id}` | design | `get_integrator` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `updateIntegrator` | PATCH | `/v1/workspaces/{workspace_id}/integrators/{integrator_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `instructIntegrator` | POST | `/v1/workspaces/{workspace_id}/integrators/{integrator_id}/landings` | implemented | `instruct_integrator` |  |  |  |  | ✓ |  |  |  |  |  |
| `listSecrets` | GET | `/v1/workspaces/{workspace_id}/secrets` | design | `list_secrets` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `createSecret` | POST | `/v1/workspaces/{workspace_id}/secrets` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `getSecret` | GET | `/v1/workspaces/{workspace_id}/secrets/{secret_id}` | design | `get_secret` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `updateSecret` | PATCH | `/v1/workspaces/{workspace_id}/secrets/{secret_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `deleteSecret` | DELETE | `/v1/workspaces/{workspace_id}/secrets/{secret_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listOperators` | GET | `/v1/workspaces/{workspace_id}/operators` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `createOperator` | POST | `/v1/workspaces/{workspace_id}/operators` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `getOperator` | GET | `/v1/workspaces/{workspace_id}/operators/{operator_id}` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `updateOperator` | PATCH | `/v1/workspaces/{workspace_id}/operators/{operator_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listRoleBindings` | GET | `/v1/workspaces/{workspace_id}/role-bindings` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `createRoleBinding` | POST | `/v1/workspaces/{workspace_id}/role-bindings` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `getRoleBinding` | GET | `/v1/workspaces/{workspace_id}/role-bindings/{role_binding_id}` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `updateRoleBinding` | PATCH | `/v1/workspaces/{workspace_id}/role-bindings/{role_binding_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `deleteRoleBinding` | DELETE | `/v1/workspaces/{workspace_id}/role-bindings/{role_binding_id}` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `issueServiceAccountToken` | POST | `/v1/workspaces/{workspace_id}/role-bindings/{role_binding_id}/tokens` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listRoleBindingTokens` | GET | `/v1/workspaces/{workspace_id}/role-bindings/{role_binding_id}/tokens` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `revokeToken` | DELETE | `/v1/workspaces/{workspace_id}/role-bindings/{role_binding_id}/tokens/{token_id}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `issueOperatorToken` | POST | `/v1/workspaces/{workspace_id}/role-bindings/{role_binding_id}/operator-tokens` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listItemProjects` | GET | `/v1/workspaces/{workspace_id}/item-projects` | implemented | `list_item_projects` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `getProjectQueue` | GET | `/v1/workspaces/{workspace_id}/projects/{project_id}/queue` | implemented | `get_project_queue` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listProjectAsks` | GET | `/v1/workspaces/{workspace_id}/projects/{project_id}/asks` | implemented | `list_project_asks` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `listItems` | GET | `/v1/workspaces/{workspace_id}/projects/{project_id}/items` | implemented | `list_items` | ✓ | ✓ | ✓ |  | ✓ |  |  | ✓ |  |  |
| `getItemThroughput` | GET | `/v1/workspaces/{workspace_id}/item-throughput` | implemented | `get_item_throughput` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `getLaneRate` | GET | `/v1/workspaces/{workspace_id}/lane-rate` | implemented | `get_lane_rate` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `getUsage` | GET | `/v1/workspaces/{workspace_id}/usage` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getProjectHandActions` | GET | `/v1/workspaces/{workspace_id}/projects/{project_id}/hand-actions` | implemented | `get_project_hand_actions` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `listBacklog` | GET | `/v1/workspaces/{workspace_id}/projects/{project_id}/backlog` | implemented | `list_backlog` | ✓ | ✓ | ✓ | ✓ | ✓ |  |  | ✓ |  |  |
| `admitItem` | POST | `/v1/workspaces/{workspace_id}/items` | implemented | `admit_item` | ✓ | ✓ |  |  |  |  |  | ✓ |  |  |
| `createAdhocJob` | POST | `/v1/workspaces/{workspace_id}/adhoc-jobs` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getItem` | GET | `/v1/workspaces/{workspace_id}/items/{item_id}` | implemented | `get_item` | ✓ | ✓ | ✓ | ✓ | ✓ |  |  | ✓ |  |  |
| `getItemTimeline` | GET | `/v1/workspaces/{workspace_id}/items/{item_id}/timeline` | implemented | `get_item_timeline` | ✓ | ✓ | ✓ | ✓ | ✓ |  |  | ✓ |  |  |
| `listItemRuns` | GET | `/v1/workspaces/{workspace_id}/items/{item_id}/runs` | implemented | `list_item_runs` | ✓ | ✓ | ✓ | ✓ | ✓ |  |  | ✓ |  |  |
| `listRuns` | GET | `/v1/workspaces/{workspace_id}/runs` | implemented | `list_runs` | ✓ | ✓ | ✓ | ✓ | ✓ |  |  | ✓ |  |  |
| `getItemFindings` | GET | `/v1/workspaces/{workspace_id}/items/{item_id}/findings` | implemented | `get_item_findings` | ✓ | ✓ | ✓ | ✓ | ✓ |  |  | ✓ |  |  |
| `getItemLog` | GET | `/v1/workspaces/{workspace_id}/items/{item_id}/log` | implemented | `get_item_log` | ✓ | ✓ | ✓ | ✓ | ✓ |  |  | ✓ |  |  |
| `createBacklogEntry` | POST | `/v1/workspaces/{workspace_id}/backlog` | implemented | `create_backlog_entry` | ✓ | ✓ |  | ✓ |  |  |  | ✓ |  |  |
| `getBacklogEntry` | GET | `/v1/workspaces/{workspace_id}/backlog/{backlog_entry_id}` | implemented | `get_backlog_entry` | ✓ | ✓ | ✓ | ✓ | ✓ |  |  | ✓ |  |  |
| `updateBacklogEntry` | PATCH | `/v1/workspaces/{workspace_id}/backlog/{backlog_entry_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `rankBacklogEntry` | POST | `/v1/workspaces/{workspace_id}/backlog/{backlog_entry_id}/rank` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `dropBacklogEntry` | POST | `/v1/workspaces/{workspace_id}/backlog/{backlog_entry_id}/drop` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `admitBacklogEntry` | POST | `/v1/workspaces/{workspace_id}/backlog/{backlog_entry_id}/admit` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `requestItemChange` | POST | `/v1/workspaces/{workspace_id}/items/{item_id}/requests` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listItemRequests` | GET | `/v1/workspaces/{workspace_id}/items/{item_id}/requests` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getDrain` | GET | `/v1/workspaces/{workspace_id}/drain` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `startDrain` | POST | `/v1/workspaces/{workspace_id}/drain` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `resumeDrain` | POST | `/v1/workspaces/{workspace_id}/drain/resume` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `amendItem` | POST | `/v1/workspaces/{workspace_id}/items/{item_id}/inputs` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getProviderConfig` | GET | `/v1/workspaces/{workspace_id}/provider-config` | implemented | `get_provider_config` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `updateProviderConfig` | PUT | `/v1/workspaces/{workspace_id}/provider-config/{stage}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listViews` | GET | `/v1/workspaces/{workspace_id}/views` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getView` | GET | `/v1/workspaces/{workspace_id}/views/{view_id}` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `saveView` | PUT | `/v1/workspaces/{workspace_id}/views/{view_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listViewRequests` | GET | `/v1/workspaces/{workspace_id}/view-requests` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `createViewRequest` | POST | `/v1/workspaces/{workspace_id}/view-requests` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `getViewRequest` | GET | `/v1/workspaces/{workspace_id}/view-requests/{request_id}` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `listConnections` | GET | `/v1/workspaces/{workspace_id}/connections` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `putConnection` | PUT | `/v1/workspaces/{workspace_id}/connections/{connection_id}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `deleteConnection` | DELETE | `/v1/workspaces/{workspace_id}/connections/{connection_id}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listBudgets` | GET | `/v1/workspaces/{workspace_id}/budgets` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `putBudget` | PUT | `/v1/workspaces/{workspace_id}/budgets/{budget_id}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `deleteBudget` | DELETE | `/v1/workspaces/{workspace_id}/budgets/{budget_id}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `listNotifyChannels` | GET | `/v1/workspaces/{workspace_id}/notify/channels` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `listAddressBindings` | GET | `/v1/workspaces/{workspace_id}/notify/bindings` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `startAddressBinding` | POST | `/v1/workspaces/{workspace_id}/notify/bindings` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `removeAddressBinding` | DELETE | `/v1/workspaces/{workspace_id}/notify/bindings/{binding_id}` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `acceptAddressBinding` | POST | `/v1/workspaces/{workspace_id}/notify/bindings/{binding_id}/accept` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `redeemBindingLink` | POST | `/v1/workspaces/{workspace_id}/notify/links/{notification_id}/redeem` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getNotifyPreferences` | GET | `/v1/workspaces/{workspace_id}/notify/preferences/{principal_id}` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `setNotifyPreferences` | PUT | `/v1/workspaces/{workspace_id}/notify/preferences/{principal_id}` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `claimDeliveries` | POST | `/v1/workspaces/{workspace_id}/notify/deliveries/claim` | implemented | `claim_deliveries` |  |  |  |  |  |  |  |  | ✓ |  |
| `recordDeliveryOutcome` | POST | `/v1/workspaces/{workspace_id}/notify/deliveries/{delivery_id}/outcome` | implemented | `record_delivery_outcome` |  |  |  |  |  |  |  |  | ✓ |  |
| `submitNotificationAnswer` | POST | `/v1/workspaces/{workspace_id}/notify/answers` | implemented | `submit_notification_answer` |  |  |  |  |  |  |  |  | ✓ |  |
| `getEffectiveDefinition` | GET | `/v1/workspaces/{workspace_id}/definitions/{kind}` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getDefaultDefinition` | GET | `/v1/workspaces/{workspace_id}/definitions/{kind}/default` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `listDefinitionVersions` | GET | `/v1/workspaces/{workspace_id}/definitions/{kind}/versions` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getDefinitionVersion` | GET | `/v1/workspaces/{workspace_id}/definitions/{kind}/versions/{version}` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `getDefinitionVersionOutcomes` | GET | `/v1/workspaces/{workspace_id}/definitions/{kind}/versions/{version}/outcomes` | implemented | `get_definition_version_outcomes` | ✓ | ✓ | ✓ |  | ✓ |  |  |  |  |  |
| `adoptDefinitionVersion` | POST | `/v1/workspaces/{workspace_id}/definitions/{kind}/versions` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `checkDefinition` | POST | `/v1/workspaces/{workspace_id}/definitions/{kind}/check` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listCredentials` | GET | `/v1/workspaces/{workspace_id}/credentials` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `setCredential` | PUT | `/v1/workspaces/{workspace_id}/credentials/{source}/{provider}/{name}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `removeCredential` | DELETE | `/v1/workspaces/{workspace_id}/credentials/{source}/{provider}/{name}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listPersonalCredentials` | GET | `/v1/workspaces/{workspace_id}/principals/{principal_id}/credentials` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `setPersonalCredential` | PUT | `/v1/workspaces/{workspace_id}/principals/{principal_id}/credentials/{provider}/{kind}/{name}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `removePersonalCredential` | DELETE | `/v1/workspaces/{workspace_id}/principals/{principal_id}/credentials/{provider}/{kind}/{name}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `updateStageCredentialSetting` | PUT | `/v1/workspaces/{workspace_id}/credential-settings/{stage}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `updateItemCredentialSetting` | PUT | `/v1/workspaces/{workspace_id}/items/{item_id}/credential-settings` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listSubscriptions` | GET | `/v1/workspaces/{workspace_id}/subscriptions` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `startCodexSignIn` | POST | `/v1/workspaces/{workspace_id}/credentials/byos/codex/sign-in` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `pollCodexSignIn` | GET | `/v1/workspaces/{workspace_id}/credentials/byos/codex/sign-in/{flow_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `cancelCodexSignIn` | DELETE | `/v1/workspaces/{workspace_id}/credentials/byos/codex/sign-in/{flow_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `startClaudeSignIn` | POST | `/v1/workspaces/{workspace_id}/credentials/byos/claude/sign-in` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `pollClaudeSignIn` | GET | `/v1/workspaces/{workspace_id}/credentials/byos/claude/sign-in/{flow_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `submitClaudeSignIn` | POST | `/v1/workspaces/{workspace_id}/credentials/byos/claude/sign-in/{flow_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `cancelClaudeSignIn` | DELETE | `/v1/workspaces/{workspace_id}/credentials/byos/claude/sign-in/{flow_id}` | implemented |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `listMembers` | GET | `/v1/workspaces/{workspace_id}/members` | implemented |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `changeMemberRole` | PATCH | `/v1/workspaces/{workspace_id}/members/{principal_id}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `removeMember` | DELETE | `/v1/workspaces/{workspace_id}/members/{principal_id}` | implemented |  | ✓ |  |  |  |  |  |  |  |  |  |
| `createInvite` | POST | `/v1/workspaces/{workspace_id}/invites` | design |  | ✓ |  |  |  |  |  |  |  |  |  |
| `acceptInvite` | POST | `/v1/workspaces/{workspace_id}/invites/accept` | design |  |  |  |  |  |  |  |  |  |  | ✓ |
| `listActingIdentities` | GET | `/v1/workspaces/{workspace_id}/acting-identities` | design |  | ✓ | ✓ | ✓ |  |  |  |  |  |  |  |
| `createActingIdentity` | POST | `/v1/workspaces/{workspace_id}/acting-identities` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
| `revokeActingIdentity` | DELETE | `/v1/workspaces/{workspace_id}/acting-identities/{acting_identity_id}` | design |  | ✓ | ✓ |  |  |  |  |  |  |  |  |
