# Frank contracts

What frank-ingest, its users and the VM rely on from this deployment. Each contract has an ID, the
exact behaviour, where it comes from, and the test that proves it. Change a contract only together
with whoever depends on it; a failing one is a finding, not a test to relax.

**Sources** are lines in the fork as deployed before the v1.0.7 migration (commit `378beecfcb`) and
in frank-ingest. `app.py` is `frank_control/app.py`, `client` is `lib/hermes-client.ts`, `chat` is
`lib/hermes-chat.ts`, `deploy` is `.github/workflows/deploy-frank.yml`, `ops` is
`docs/azure-deployment.md`.

**Tests** are in `tests/frank_contracts/` and drive a real container, started like production, against
a stub model and a stub MCP server. They use dummy keys and make no model calls.

The old image is production: build it from the branch that deploys, `frank-quincy-integration`
(`40beedc153` or later), so the upgrade contracts start from sessions production itself wrote, with
its user keys and keyed session ids.

```
git worktree add --detach ../frank-prod origin/frank-quincy-integration
docker buildx build --load -t frank:old ../frank-prod
docker buildx build --load -t frank:new .
FRANK_IMAGE=frank:new FRANK_OLD_IMAGE=frank:old \
  python -m pytest tests/frank_contracts --confcutdir=tests/frank_contracts \
  -c /dev/null --rootdir=tests/frank_contracts -p no:cacheprovider
```

The suite starts containers with the idle command, like the deploy does by default;
`Stack(shared_gateway=True)` starts one with `gateway run`, which the old image gets, as in production.

They need only docker and pytest. Without `FRANK_OLD_IMAGE` the UPG, RB and DEP contracts skip.
Results for both versions are in `docs/hermes-v1.0.7-migration.md`.

## Compatible for one version

Hosts are updated one after another, and frank-ingest is released separately. So a new frank-control meets
an old frank-ingest and the other way round, for hours or days. **Every change to the HTTP API below, to the settings
or to what `frank-ingest`'s MCP server is sent stays compatible for one version:**

- What is removed or renamed stays for one more release: endpoints, fields, reasons, status codes, settings.
- What is new is optional for the other side.
- Run the contracts against the released image too (`FRANK_IMAGE=<old>`): what frank-ingest sends today must pass on both.

## frank_control HTTP API and its auth

| ID | Behaviour | Source | Test |
|---|---|---|---|
| API-1 | `GET /health` answers `200` without auth, with exactly `{"ok": true, "blocked": <count>, "checked_age_s": <seconds>}`: how many assistants the last re-check round left blocked (SEC-5), and how long ago that round completed (since frank-control started when none has). Read from memory, no names. | app.py `health` | `test_health_is_open_and_counts_only` |
| API-2 | Provision, chat and capacity answer `401 {"detail": "unauthenticated"}` unless the bearer equals `FRANK_PROVISION_SECRET`, or `FRANK_PROVISION_SECRET_PREVIOUS` when that is set, exactly, and do nothing. | app.py:82 | `test_wrong_or_missing_bearer_is_401`; capacity, unit: `tests/frank_control/test_capacity.py`; second secret, unit: `tests/frank_control/test_previous_secret.py` |
| API-3 | A server secret that is unset or under 43 characters gives 503, never open access, also when a previous secret is set. A previous secret that is empty or under 43 characters grants nothing and leaves the first one working. | app.py:67 | `test_unusable_server_secret_is_503_never_open`; unit: `tests/frank_control/test_previous_secret.py` |
| API-4 | An invalid slug or a role other than admin/volunteer gives 400. | app.py:152, 159 | `test_bad_slug_or_role_is_400` |
| API-5 | Chat for a missing profile gives `404 {"detail": "profile frank-<slug>-<role> not provisioned"}`. frank-ingest matches the status and the words "not provisioned" to repair the campaign. | app.py:439; client:28 | `test_unprovisioned_profile_is_the_404_frank_ingest_matches_on` |
| API-6 | A profile without a port or key gives 409; while a provision runs it gives API-5's 404, because it is probably being created. | app.py:445 | `test_profile_without_api_server_settings_is_409` |
| API-7 | Chat answers 400 `invalid session_key` for a `session_key` that is not `web:<positive integer>`, before anything is proxied. The key names whose chat it is, whose sessions search reads and which user frank-ingest attributes a tool call to. | decision 2026-12-24 | `test_a_session_key_that_is_not_a_signed_in_user_is_400`; unit: `tests/frank_control/test_chat_session_key.py` |
| API-8 | `GET /frank/capacity` answers exactly `{"mem_available_bytes", "cap", "used", "gateways_running"}`: the host's available memory, the campaign cap (`null` when it is off), campaigns with an admin profile, and campaign gateways whose process is up. | `frank_control/app.py` `host_capacity` | contract: `test_a_full_host_refuses_a_new_campaign_and_reports_its_capacity`; unit: `tests/frank_control/test_capacity.py` |

## Provisioning

| ID | Behaviour | Source | Test |
|---|---|---|---|
| PROV-1 | Provision creates `frank-<slug>-admin` and `-volunteer` and returns `ok`, `campaign_id` and per role `name`, `already_existed: false`, `port`. | app.py:371; client `ProvisionCampaignResult` | `test_provision_response_and_ports` |
| PROV-2 | A new profile holds the rendered role prompt, the campaign's MCP URL and key, the role's tool list, the toolset allowlist, and provider, model, URL and key from `FRANK_MODEL_*`; `.env` holds host, port, gateway key and `AZURE_FOUNDRY_API_KEY`. Files with keys are 0600, the profile directory 0700. | app.py:207, 228, 284 | `test_what_a_new_profile_contains`, `test_profile_secrets_are_private_to_the_service_user` |
| PROV-3 | Provisioning again changes no file and returns `already_existed: true`. frank-ingest mints a new key on every repair, so a rewrite would burn keys. A profile whose gateway is down or still blocked (a first start that failed, a park) is checked and started instead, as on a refresh; the answer is the same. A profile without a port is a creation that was cut off: it is completed with this call's key and answered as a new one (not by a `refresh`). | app.py:380; chat | `test_reprovision_changes_nothing` |
| PROV-4 | `refresh: true` rewrites prompt, tool list and toolset allowlist, and leaves `.env`, the MCP key and the model alone. | app.py:234 | `test_refresh_rewrites_policy_and_keeps_state` |
| PROV-5 | The first chat after provisioning answers within frank-ingest's retries: 6 attempts, 3 s apart. | chat:79 | `test_first_chat_after_provisioning_fits_frank_ingests_retry_window`; under VM limits: capacity section of the migration doc |
| PROV-6 | Provisioning does not need the model endpoint to answer. | app.py:313 | `test_provisioning_does_not_need_the_model_endpoint` |
| PROV-7 | Provisioning one campaign does not stall another's chat: a reply that is streaming keeps arriving while gateways start. Provisions run one at a time in a worker thread, each to its end even when its caller goes away; the next one, a retry included, waits its turn. `held_seconds` is the time spent in gateway start and stop, without that wait. | `frank_control/app.py` `_provision_in_turn` | `test_other_campaigns_can_chat_while_one_is_being_provisioned`, `test_a_streaming_reply_keeps_flowing_while_another_campaign_is_provisioned`; unit: `tests/frank_control/test_provision_off_loop.py` |
| PROV-8 | Each role is provisioned on its own, on creation and refresh: a failure in one never skips the other. With any role failing the answer is 500 `{"ok": false, "campaign_id", "roles": [{"role", "ok", "code"}]}` (`code` only on a failed role: `start_failed`, `start_timeout`, `tool_lists_invalid`, `park_failed`, `stop_failed`, `unpark_failed`, `park_not_removed`, `provision_failed`), never exception text or command output; details go to the service log. Only gateways that started are waited on. | `frank_control/app.py` `provision` | unit: `tests/frank_control/test_provision_tool_lists.py` |
| PROV-9 | A host holds at most `FRANK_MAX_CAMPAIGNS` campaigns (missing or invalid: 7; `0`: no cap). A campaign with neither profile gets 503 `{"detail": {"reason": "capacity", "cap", "used"}}` once the cap is reached, and nothing is created. A campaign with either profile, and any `refresh: true`, passes. | `frank_control/capacity.py` `refuse_when_full` | `test_a_full_host_refuses_a_new_campaign_and_reports_its_capacity`; unit: `tests/frank_control/test_capacity.py` |
| PORT-1 | Ports come from 21000-28999 and differ per profile. | app.py:96, 187 | `test_provision_response_and_ports` |
| PORT-2 | Every profile has its own port and its own gateway key. | app.py:403 | `test_every_profile_has_its_own_port_and_key` |
| PORT-3 | Only 8910 listens beyond loopback inside the container. | app.py:405 | `test_gateways_listen_on_loopback_only` |
| PORT-4 | With the idle container command, only frank-control and the campaign gateways listen on a TCP port in the container, loopback included. | ops "`FRANK_SHARED_GATEWAY`" | `test_only_frank_control_and_the_campaign_gateways_listen` |

## Chat

| ID | Behaviour | Source | Test |
|---|---|---|---|
| CHAT-1 | Streaming chat is SSE with OpenAI chunks: text in `choices[0].delta.content`, `model` echoed, `usage` filled, then `[DONE]`. | app.py:462; client `streamHermesChat` | `test_stream_shape_matches_what_hermes_client_parses` |
| CHAT-2 | Without `stream`, the reply is one OpenAI JSON object. | app.py:457 | `test_non_streaming_returns_openai_json` |
| CHAT-3 | The model called is the profile's, on Azure's Responses API with the `api-version` from the URL, never the `frank-hermes` alias; nothing is stored at the provider. | ops "Model/provider" | `test_model_request_goes_to_the_configured_azure_deployment` |
| CHAT-4 | The role prompt and the request's system message both reach the model. | `docs/architecture/integrations.md`, spoken summary | `test_role_prompt_and_request_system_message_both_reach_the_model` |
| CHAT-5 | Text arrives while the model is still generating. | app.py:462 | `test_text_arrives_while_the_model_is_still_generating` |
| CHAT-6 | When the model endpoint fails, the turn ends within a minute. | user-visible | `test_model_outage_ends_the_turn_promptly` |
| CHAT-7 | When the model endpoint fails, or a turn ends incomplete for any reason, no text of Hermes's own is sent as the assistant's answer: model text arrives as it streams, and an incomplete turn's `final_response` (failure copy such as "... send /retry ...", "Model generated invalid tool call", "Context compression is already running"), the iteration-budget fallback ("I ran out of steps for this turn ...") and the interrupt notice are logged on the server instead; both routes apply one rule; the finish chunk carries the error. A completed answer, and model text cut short by length, still arrive. In a frank profile both routes fail closed: an incomplete turn's `final_response` is sent only when it is known model text (a real budget summary, or text cut short by length without a Hermes notice); Hermes's budget fallback is flagged where it is produced. | client `onDelta`; both chat routes; `gateway/platforms/api_server_openai_routes.py` | `test_model_outage_is_not_presented_as_an_answer`; unit: `tests/gateway/test_frank_failed_turn_text.py` |
| CHAT-8 | A campaign tool call reaches frank-ingest's MCP server with its arguments, and the result reaches the model. | app.py:295 | `test_campaign_tool_round_trip` |
| CHAT-9 | The `<!--speak-->` fence passes through unchanged. | `lib/spoken-summary.ts` | `test_spoken_summary_fence_survives` |
| CHAT-10 | History sent by the client reaches the model in order. | `integrations.md` | `test_history_sent_by_the_client_reaches_the_model_in_order` |
| CHAT-11 | A turn without tools costs one model call. | model cost | `test_a_plain_turn_costs_one_model_call` |
| CHAT-12 | Several people can chat with one assistant at once. | product | `test_two_people_can_chat_at_once` |

## Sessions and memory

| ID | Behaviour | Source | Test |
|---|---|---|---|
| SESS-1 | Turns of one conversation are saved under `api-` + the first 16 hex digits of sha256(user key, newline, system prompt, newline, first user message), the user key being the request's `X-Hermes-Session-Key` (`web:<user id>`): exactly production's id (`a5000218c00`). Without the header the key and its newline are left out, as upstream does. | `integrations.md`; `gateway/platforms/api_server.py` `_derive_chat_session_id` | `test_transcript_is_saved_under_the_fingerprint_session_id`; unit: `tests/gateway/test_frank_user_key.py` |
| SESS-2 | What an assistant remembers is in the prompt of its later, new conversations. A running conversation keeps the prompt it started with. | `FRANK_PLATFORM_TOOLSETS` | `test_memory_persists_and_stays_in_its_profile` |
| SESS-3 | `session_search` finds earlier conversations of the same profile. | `FRANK_PLATFORM_TOOLSETS` | `test_session_search_finds_own_profile_history_only` |
| SESS-4 | Every call to the MCP server named `frank-ingest` carries `_meta["quincy/session-key"]` = the request's `X-Hermes-Session-Key` when it is `web:<positive integer>`, beside the progress token; frank-ingest attributes the call to that signed-in user. The key reaches the turn as its own value beside the session's internal route key (`bound_user_key()`). No other MCP server receives it, and without a bound key nothing is sent. The prompts no longer ask the model for an id. | `tools/mcp/handlers.py`; `gateway/session_context.py`; production `c29e5bbe8a1`, `a23c698195` | `test_campaign_tools_are_told_which_user_the_turn_is_for`; unit: `tests/tools/mcp/test_frank_session_key_meta.py`, `tests/gateway/test_frank_user_key.py` |
| SESS-5 | In a frank profile `session_search` finds only the signed-in user's own sessions: those whose lineage root is owned by the request's `X-Hermes-Session-Key` (`web:<user id>`): its owner record, written when the API session was first bound, or the key production stamped on it. Another user's or an unowned session reads as missing; another profile (`profile=`, `<profile>/<id>`, or any further `/` after the own profile's prefix) is refused before anything is opened, with one message for existing and unknown profiles; without a valid bound key nothing is returned; the store is paged past other users' stronger matches (up to 2000 rows); the number of sessions searched is not reported. Ported from production (`3b6c817e669`). | `tools/frank_session_scope.py` | `test_session_search_finds_only_the_signed_in_users_own_sessions`; unit: `tests/tools/test_frank_session_scope.py` |
| SESS-6 | Two users who open with the same first message (and system prompt) get separate sessions, transcripts and owners. Each API session records the user key it was opened with as its owner (`frank.session.owner.v1.<id>` in `state_meta`), written once and never overwritten. | `gateway/platforms/api_server.py`; `persistence/sqlite/authority/_binding_api.py` | `test_two_users_opening_with_the_same_words_get_separate_chats`; unit: `tests/gateway/test_frank_user_key.py` |

## Isolation and the tool boundary

| ID | Behaviour | Source | Test |
|---|---|---|---|
| ISO-1 | The model is offered exactly its role's campaign tools, for as long as the gateway runs. A volunteer cannot reach an admin or operator tool by naming it. | app.py:101-114 | `test_the_model_is_offered_exactly_the_roles_tools`, `test_a_volunteer_cannot_reach_an_admin_tool_even_by_name`, `test_campaign_tools_stay_offered_long_after_boot` |
| ISO-2 | Each campaign calls MCP with its own key. | app.py:297 | `test_each_campaign_calls_mcp_with_its_own_key` |
| ISO-3 | Memory and history never cross a campaign or a role. | one profile per role | `test_memory_persists_and_stays_in_its_profile`, `test_session_search_finds_own_profile_history_only` |
| ISO-4 | One profile's gateway key does not open another's. | app.py:407 | `test_one_profiles_key_does_not_open_another_profiles_gateway` |
| SEC-1 | Besides campaign tools, only memory, todo, session search, `read_file` and `search_files` are offered: no shell, file writing, code, browser, web, cron, delegation or connectors. | app.py:141, 146; `FRANK_PLATFORM_TOOLSETS` | `test_the_model_is_offered_exactly_the_roles_tools` |
| SEC-2 | If the model calls such a tool anyway, nothing runs and no other campaign's credentials come back. | app.py:126 | `test_forced_calls_to_unoffered_tools_do_nothing`, `test_another_campaigns_credentials_cannot_be_read` |
| SEC-3 | No secret appears in the container log or the gateway logs. | ops | `test_secrets_do_not_reach_the_container_log` |
| SEC-4 | Refresh plus a gateway restart closes the boundary on a profile that lacks the allowlist. | app.py:278 | `test_documented_gateway_restart_applies_a_refreshed_tool_list` |
| SEC-5 | An assistant whose tool lists cannot be applied does not start. At every container start the policy first re-applies this release's lists (toolset allowlist, `connections` declined, the role's frank-ingest campaign tools, resources and prompts off where unset), then verifies them: a frank profile with a missing or unreadable `config.yaml`, a toolset Hermes does not know, any MCP server besides frank-ingest, frank-ingest without an allowlist or with resources, prompts or events on, an enabled plugin, the skill curator on, or a machine-wide `/etc/hermes/config.yaml` that is unreadable or sets `mcp_servers`, `plugins`, `platform_toolsets`, `toolsets`, `agent.disabled_toolsets` or `curator`, is parked and its gateway stays down; the other assistants start. `/frank/provision` verifies a new profile before starting it and a refresh before keeping one; a failure parks it (a running gateway is stopped) and answers 500 with that role's code `tool_lists_invalid` (PROV-8); `park_failed` when it could not be parked, `stop_failed` when that stop failed and the gateway may still be serving. Also refused: a context engine plugin, an external memory provider or shell hooks, in the profile or the managed config layer. A gateway is stopped through its s6 slot (`s6-svc -d`: live turns end, s6 does not restart it, no disk is needed), before the park is written; stopping and parking are both attempted and reported, and chat answers 409 `profile <name> is parked` for a parked profile. Also refused: anything in the profile's `hooks/` or `plugins/` folder (code Hermes loads at gateway start), or in the managed config folder's. A parked profile starts again automatically at the next start or refresh whose check passes: it is set to running first, then any park marker is cleared (never in a profile folder that is a symlink or not directly under `profiles/`: such a profile stays parked and is logged, by the start check, provisioning and the loop alike); a passing refresh always starts the gateway and waits until it listens. A profile parked at creation already has its port and key. **While frank-control runs**, a re-check loop (`frank_control/reconcile.py`) checks every frank profile again: once at frank-control's start, before it serves a request (so a restart after a kill is covered), then every `FRANK_RECHECK_INTERVAL_S` seconds (60 by default). A profile whose lists fail (any error during the check counts) has its gateway stopped, if it is up, and is then parked if the disk allows; one profile's error never skips the others. A blocked profile whose lists pass again is checked once more right before the start, then unblocked and started, at most one per round; one whose lists fail is never started. This includes a gateway stopped by hand (nobody stops an assistant on purpose), and one the loop stopped on a read-only folder, which has no block on disk. A round in which nothing changed starts no process and writes nothing. Provisioning, refresh and the loop use one per-profile check under one per-profile lock. When running is set but the park marker cannot be removed, the line says the gateway will start and removal will be retried, and the next round retries it. A gateway restarted on failing lists can serve for up to one round. `/health` reports the count of blocked profiles and the age of the last round (API-1). | `frank_control/profile_policy.py`; `frank_control/reconcile.py`; `frank_control/app.py`; `docker/cont-init.d/016-frank-profile-policy` | `test_an_assistant_whose_tool_lists_cannot_be_applied_does_not_start`, `test_a_release_that_changes_a_roles_campaign_tools_re_applies_them`; unit: `tests/frank_control/test_profile_policy.py`, `tests/frank_control/test_provision_tool_lists.py`, `tests/frank_control/test_reconcile.py`, `tests/frank_control/test_recheck_app.py`; contract: `test_the_recheck_loop_stops_an_assistant_whose_lists_break_while_it_runs`, `test_a_gateway_restarted_on_hand_edited_lists_is_stopped`, `test_the_start_round_stops_a_broken_assistant_after_frank_control_is_killed`, `test_broken_lists_in_a_read_only_folder_are_still_stopped`, `test_a_gateway_stopped_by_hand_whose_lists_pass_is_started_again` |

## Read-only file tools

Decided 2026-12-23 for v1.0.7: both roles may read and search files in their own profile folder. The
limit is `tools/builtin/files/profile_confinement.py`; it applies to every profile named
`frank-<campaign>-(admin|volunteer)`, so no setting can switch it off, and it refuses when it cannot be
applied. Unit tests for each rule are in `tests/frank_control/test_file_confinement.py`.

| ID | Behaviour | Source | Test |
|---|---|---|---|
| FILE-1 | Both roles are offered `read_file` and `search_files` (toolset `file_read`) and no other file, shell or code tool; `write_file`, `patch`, `terminal` and code execution stay off. | `FRANK_PLATFORM_TOOLSETS`; `tools/toolsets.py` `file_read` | `test_the_model_is_offered_exactly_the_roles_tools`; unit: `test_allowlist_grants_the_two_read_tools_and_nothing_dangerous` |
| FILE-2 | A file in the profile folder is read, by a relative path (anchored at the folder) or an absolute one. | decision 2026-12-23 | `test_a_file_in_the_profile_folder_is_read` |
| FILE-3 | Every path is resolved (`~`, `..`, symlinks) and refused unless it lies inside the active profile's folder: another profile's file, the Hermes root, `/etc/passwd`, a `../` path and a symlink in the folder pointing out are refused. | decision 2026-12-23 | `test_a_path_outside_the_profile_folder_is_refused` |
| FILE-4 | Inside the folder only `SOUL.md`, `workspace/`, `plans/`, `skills/` (without `skills/.curator_backups/` and `skills/.hub/`) and `memories/` can be read, listed or searched; everything else is refused: keys and their copies, databases, `sessions/`, `logs/`, caches, uploads, runtime state and anything a later Hermes adds. Secret-shaped names (`.env*`, `*.bak*`, `*.db*`, `*.pem`, `*.key`, `id_rsa*`, `credentials*`, `*token*.json`, ...) are refused inside those folders too. Matching is case-insensitive. All volunteers of a campaign share one profile, so the rest of the folder holds other users' chats and uploads. Hermes's own read denylist applies as well. | decision 2026-12-23; allowlist approved after review | `test_secrets_and_other_users_data_in_the_folder_are_refused`; unit: `test_the_reviewers_planted_files_are_not_readable_listable_or_searchable` |
| FILE-5 | A content search never returns lines from a refused file or from outside the folder: a search for the campaign's MCP key, the model key or another user's chat finds nothing, in every output mode. | decision 2026-12-23 | `test_a_search_for_the_campaign_or_model_key_finds_nothing` |
| FILE-6 | Listing the folder (`read_file` on a directory) shows only the readable entries above; listings and file-name searches show no refused entry and no symlink that leads out. | decision 2026-12-23 | `test_listing_the_folder_hides_refused_entries` |

## Restarts, data, upgrade, deploy

| ID | Behaviour | Source | Test |
|---|---|---|---|
| BOOT-1 | After a container restart every assistant answers on its old port, without an operator. | ops "The containers" | `test_container_restart` |
| BOOT-2 | The same after the container is recreated on the same data. | deploy | `test_container_recreated_on_the_same_volume` |
| BOOT-3 | The same after a hard kill, with intact databases. | VM reboot | `test_hard_kill_of_the_whole_container` |
| BOOT-4 | A crashed gateway restarts without touching the others. | s6 | `test_a_crashed_gateway_comes_back_alone` |
| BOOT-5 | A crashed frank_control restarts. | `docker/s6-rc.d/frank-control` | `test_a_crashed_frank_control_comes_back` |
| BOOT-6 | The documented `hermes -p <profile> gateway restart` works and applies a changed tool list. | ops "A prompt change needs no restart" | `test_documented_gateway_restart_applies_a_refreshed_tool_list` |
| BOOT-7 | Chat to a gateway that is down delivers no text, so frank-ingest may retry; other assistants keep working. (The test runs with the re-check loop's interval at an hour, since the loop starts a stopped gateway again: SEC-5.) | chat:98 | `test_chat_to_a_dead_gateway_fails_without_text` |
| BOOT-8 | Campaign tools are still offered a minute after boot. | found in v1.0.7 | `test_campaign_tools_stay_offered_long_after_boot` |
| BOOT-9 | With the idle container command (`sleep infinity`) frank-control and every campaign gateway run, and no shared host gateway, also on data that records the shared one as running; the same after a restart, a stop and start, a hard kill and a gateway crash. With `gateway run` the shared gateway runs too. | `hermes_cli/container_boot.py` `_runs_without_shared_gateway`; ops "`FRANK_SHARED_GATEWAY`" | `test_the_assistants_run_without_the_shared_gateway`, `test_a_killed_gateway_comes_back_without_the_shared_one`; unit: `tests/frank_control/test_container_command.py` |
| DATA-1 | Conversations survive recreating the container. | ops | `test_container_recreated_on_the_same_volume` |
| DATA-2 / UPG-2 | An upgrade keeps `.env`, prompt, model, MCP entry, memories and every message, and sets the toolset allowlist to v1.0.7's (which adds `file_read`). | ops | `test_settings_keys_prompts_and_transcripts_are_carried_over` |
| UPG-1 | Existing assistants answer after the upgrade without an operator. | new | `test_every_existing_assistant_answers_without_operator_action` |
| UPG-3 | Every conversation production stamped with its user's key continues in its own session after the upgrade, several per user, each user's own; new conversations know old memories. | new | `test_an_old_conversation_continues_in_the_same_session`, `test_a_new_conversation_knows_what_was_remembered_before_the_upgrade`; unit: `test_every_stamped_chat_of_a_user_continues_after_the_upgrade` |
| UPG-4 | Search finds the user's own conversations from before the upgrade, those that carry the user's key. Older, unkeyed ones belong to nobody and are found by nobody (SESS-5). | new | `test_search_finds_conversations_from_before_the_upgrade` |
| UPG-5 | A second start changes no configuration. | new | `test_a_second_start_changes_no_configuration` |
| UPG-6 | New campaigns can be added after the upgrade. | new | `test_new_campaigns_can_be_added_after_the_upgrade` |
| RB-1 | The old image with the pre-upgrade backup works, with all data up to the backup. | new | `test_old_image_with_its_backup_is_fully_restored`, `test_the_backup_the_deploy_made_restores_the_old_version` |
| DEP-1 | A deploy keeps the operator's `FRANK_*`/`HERMES_*` settings; image-baked variables come from the new image. | deploy:80 | `test_the_real_deploy_script_upgrades_the_vm` |
| DEP-2 | A deploy prints no secret. The log is public. | deploy:109 | same |
| DEP-3 | The container is published on 127.0.0.1 only and the previous image is kept. | deploy:97, 111 | same |
| DEP-4 | If the backup fails, the old version keeps running. | new | `test_a_failed_backup_leaves_the_old_version_running` |
| DEP-5 | A deploy reports `FRANK_DEPLOY_OK` only once every assistant's gateway answers an authenticated request with its own key, waiting up to 420 s after `/health`; otherwise `FRANK_DEPLOY_FAILED` with the names of those that do not. Only names and counts are printed. | deploy | `test_the_real_deploy_script_upgrades_the_vm`, `test_the_deploy_fails_while_an_assistant_does_not_answer` |
| DEP-6 | Every deploy leaves an owner-only backup that restores the previous version. The backup directory is 700 and keeps the newest three archives; a failed backup leaves no half-written file, and half-written files left by a cancelled deploy are removed before the next backup. | new | `test_the_backup_the_deploy_made_restores_the_old_version`, `test_the_real_deploy_script_upgrades_the_vm`, `test_a_failed_backup_leaves_the_old_version_running` |
| DEP-7 | A deploy starts the container with `sleep infinity`, or with `gateway run` when the running container has `FRANK_SHARED_GATEWAY` set to `1`, `true` or `yes`; the setting is carried over. | deploy; ops "`FRANK_SHARED_GATEWAY`" | `test_the_real_deploy_script_upgrades_the_vm`, `test_the_setting_brings_the_shared_gateway_back_and_is_carried_over` |
| DEP-8 | A deploy applies `/opt/hermes-env-changes` once: `NAME=value` adds or replaces a `FRANK_*`/`HERMES_*` setting, a bare `NAME` removes it. The file is deleted once the new container has started; a malformed line stops the deploy before anything is touched. No value is printed. | deploy; ops "Changing a setting" | unit: `tests/frank_control/test_deploy_settings.py` |

## Checked by hand

| Behaviour | Check |
|---|---|
| Azure accepts v1.0.7's requests for `gpt-5.6-luna` | One chat per role on the rehearsal copy with the real key |
| frank-ingest's real MCP server works with v1.0.7's MCP client | Ask an admin assistant for the field status |
| TLS through Caddy at `agent.quincy.run` | `curl https://agent.quincy.run/health` after cutover |
| `az vm run-command` and ACR access in the workflow | First run of the deploy workflow |
| Answer quality and tone | Compare a few real questions on the rehearsal copy |
