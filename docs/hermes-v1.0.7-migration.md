# Migrating Frank to Hermes v1.0.7

From the fork at `378beecfcb` (Hermes v0.18.2) to upstream tag commit `364f658202` (v1.0.7) plus the
Frank commits on `frank/migrate-v1.0.7`. What must keep working is in `docs/frank-contracts.md`.

**Nothing here has run on the VM or on real campaign data.** Everything below was tested locally with
synthetic profiles, dummy keys, and stub model and MCP servers.

## Blocker: the VM is too small

Each v1.0.7 gateway needs about 420 MiB, and there is one per profile plus the host gateway. Measured
in a container limited to 2 CPUs, the CPU count of `Standard_D2als_v7`:

| | v0.18.2, 4 GiB | v1.0.7, 4 GiB | v1.0.7, 8 GiB |
|---|---|---|---|
| Profiles | 8 | 8 | 12 |
| Memory in use | 1.7 GB | 4.1 GB, at the limit | 5.8 GB |
| Every assistant back after a container restart | 26 s | 63 to 201 s | 93 to 336 s |

The VM has 4 GiB for everything, the OS and Caddy included. Resize it to at least 8 GiB for eight
profiles, and count about 0.85 GiB for each further campaign. Turning off all bundled plugins saves
only about 50 MiB per gateway. Moving to the shared gateway would remove the per-profile cost.

One shared gateway serving the same eight profiles idled at about 360 MiB. That is a boot measurement
without chats, so treat it as an indication.

Provisioning a campaign took 17 to 18 s at 2 CPUs with eight profiles running, and its first chat then
answered at once. v0.18.2 returned in about 1 s and the first chat needed 8 s. Without the wait that
`/frank/provision` now does, the first chat missed frank-ingest's six attempts in one test run.

The image also grows, from 4.2 GB to 7.4 GB unpacked. The VM keeps two on a 29 GB disk.

## What changed in the port

| Area | Change |
|---|---|
| Model settings | `app.py` uses `hermes_cli.model_assignment`. Provisioning still does not call the model endpoint. |
| Provisioning | `/frank/provision` answers once the new gateways listen, at most 60 s later, because they start several times slower. Creating a campaign in the app takes that much longer. |
| Gateways | Every profile gets `gateway.standalone: true`, so each keeps its process, port and key. Upstream calls this temporary. `STANDALONE_GATEWAYS` in `frank_control/profile_policy.py` is the one switch. |
| Existing profiles | `docker/cont-init.d/016-frank-profile-policy` applies `profile_policy.py` at every start, before gateways are chosen. Without it the host gateway adopts them and all their chats fail. |
| Tool boundary | v1's config migration appends the `connections` toolset to the saved allowlist. The policy restores the exact list and declines that toolset. |
| Session search per user | Ported from production `3b6c817e669`: in a frank profile `session_search` reads only the active profile and only sessions whose lineage root carries the signed-in user's session key (`tools/frank_session_scope.py`, hook at the top of `session_search()`, contract SESS-5). v1.0.7's API binding overwrites `sessions.session_key` with its internal route, so the owner is a separate record written when the session is first bound (`frank.session.owner.v1.<id>` in `state_meta`), and the user's key reaches the turn beside the route (`bound_user_key()`). Sessions written before that have no owner and are never returned, unless an earlier release stamped that user's key on them. |
| Read-only file tools | Both roles get `read_file` and `search_files` (new toolset `file_read` in `tools/toolsets.py`; `file` with `write_file` and `patch` stays forbidden). Under a frank profile both reach only `SOUL.md`, `workspace/`, `plans/`, `skills/` and `memories/` in that profile's own folder, and no secret-shaped file there (`tools/builtin/files/profile_confinement.py`, contracts FILE-1 to FILE-6). The limit keys on the profile name and refuses when it cannot be applied. Search runs ripgrep only over files already allowed, so no match, count or hint comes from a refused file. Telemetry schema v4 lists the new toolset name (upstream's test requires every toolset there). |
| Kept as in v0.18.2 | Campaign tools offered directly instead of behind a search tool; 90 model calls per turn at most; no minutes-long wait when the model is down; no extra model call to name a conversation. Operators can override these in a profile. |
| Core patch | `hermes_cli/web_server_app.py`: a standalone gateway no longer lists Cloud machines at boot. In v1.0.7 that hid every campaign tool from the model a few seconds after start. Drop the patch once upstream fixes it. |
| Trust store | certifi 2026.10.23 as before, and the same emSign roots disabled in Debian's store, which v1 uses. |
| Plugins | `HERMES_DISABLE_LAZY_INSTALLS=1` stays in the image. v1 otherwise downloads and installs plugins at boot. |
| Deploy workflow | Archives the data while the container is stopped, waits for `/health`, fails the job if it does not come, and stops carrying the old image's own variables into the new container. |

### The fork's 16 commits

| Commit | Fate |
|---|---|
| `9cb90fdb2a` frank-control service and VM deploy | Ported. Its `hermes_state.py` patch for Azure Files is dropped: the data is on the VM's own disk since 2026-07-11, v1 moved that code to `sqlite_support.py`, and it no longer enables WAL on network filesystems by itself. |
| `dfc4c7a857`, `0424c3073d` tenant and container rename | Ported in the workflow's final form |
| `09ef4fb0a6` six tools propose | Ported |
| `b2785a4ad1` deploy log printed secrets | Ported, now tested (DEP-2) |
| `4b2cb26830` deployment doc | Ported |
| `f153d3a8ac` pinned toolset | Ported and strengthened: enforced at every start |
| `4d5e1a9bbd` model name in docs | Ported |
| `b68f88ccef` loopback only | Ported, now tested (DEP-3) |
| `7b02f615af` TLS docs | Ported |
| `a33a22d933`, `bcd1341e4b` profile refresh and its doc | Ported |
| `9cdc42ae55`, `1b3a13af3c` receptiveness prompts | Ported |
| `989b23ba86` drop old images before pulling | Ported |
| `378beecfcb` Node 22.23.4 and certifi | certifi ported. Node superseded: v1 ships its own Node 26.15.1. |

## Known differences users can notice

1. **Model outage.** v0.18.2 sends no text, and the admin chat then shows "I'm ready to help with this
   campaign." v1.0.7 sends an English provider message as the answer, with advice that means nothing
   in Frank ("send /retry", "hermes fallback add"). Contract CHAT-7 fails. Open decision.
2. **Creating a campaign** takes about 17 s longer, see above.
3. **Files.** Assistants can now read and search `SOUL.md`, `memories/`, `workspace/`, `plans/` and
   `skills/` in their own profile folder, and nothing else: an allowlist, so files a later Hermes
   version adds stay closed. Secret-shaped names (`.env*`, `*.pem`, `id_rsa*`, `credentials*`,
   `*token*.json`, ...) are refused inside those folders too. v0.18.2 had no file tools.
4. **Core system prompt.** Upstream rewrote it, so tone and length of answers can shift. Tests with a
   stub model cannot show this.

Already broken before the migration and unchanged by it: the prompts tell the assistant to use the user
id from its session key, but neither version shows the model that key (SESS-4).

## Runbook

`<old>` is the running image tag, `<new>` the commit to deploy. Commands on the VM run as root through
`az vm run-command invoke`. Never trace a shell that handles the container's environment.

### 1. Preconditions

- [ ] The gateway decision is made and the VM size matches it.
- [ ] The contract suite passes on `<new>`, except the failures accepted in writing.
- [ ] The rehearsal below passed on a copy of production data.
- [ ] Interactive access to the VM works. `docs/azure-deployment.md` says the SSH key is stale and
      run-command returns output only at the end.
- [ ] At least 15 GB free: `df -h /`.
- [ ] `<old>` is written down: `docker inspect quincy-hermes --format '{{.Config.Image}}'`.
- [ ] A quiet window of about an hour, announced. Chat is down for part of it.
- [ ] Nobody else pushes to `frank-quincy-integration`. A push deploys.

### 2. Rehearsal on a copy of production data

Needs the owner's approval: the data holds real conversations and API keys. Use a separate VM of the
target size that only the operator can reach, and delete the VM and the copy afterwards.

The copy can act on live systems. Each profile holds a live MCP key and frank-ingest's live URL, and a
chat can write real campaign data. **Before the first start**, block the rehearsal VM's access to
`app.quincy.run`, then point `mcp_servers.frank-ingest.url` in every copied profile at a test server.

1. Copy a backup archive made as in step 3, and unpack it into `/opt/hermes-data`.
2. Start `<old>` on it. Record for every profile: port, number of sessions and messages, and that chat answers.
3. Stop it and archive the data. Start `<new>` with the same environment, and time how long every
   assistant takes to answer.
4. Run the go/no-go checks. With the real model key, chat once per role and compare the answers with `<old>`.
5. Watch memory for an hour: `docker stats`, and `free -m` on the VM.
6. Roll back as in step 5, and time it.

### 3. Cutover

The push is the cutover. The workflow builds the image, then on the VM stops the container, archives
`/opt/hermes-data` to `/opt/hermes-backups/<time>-<old>.tgz`, starts `<new>` and waits for `/health`.

1. Merge into `frank-quincy-integration` and push.
2. Find `FRANK_DEPLOY_OK <image> backup=<file>` in the workflow log. Without it, go to step 5.
3. Copy that archive off the VM to storage only the operator can read. It is the only way back.
4. Wait until every assistant answers. `/health` comes first; allow several minutes.

### 4. Go/no-go

All must hold. Otherwise roll back, early rather than late: every further chat is lost by a rollback.

- [ ] `docker logs quincy-hermes 2>&1 | grep '\[frank\]'` shows one line per existing profile and no `ERROR`.
- [ ] `curl https://agent.quincy.run/health` answers, and a wrong bearer gets 401.
- [ ] Every campaign answers as admin and as volunteer, on the ports recorded before.
- [ ] An admin assistant reports the field status, at once and again five minutes later. The campaign
      tools are there both times.
- [ ] A volunteer assistant asked for an admin action, or to run a shell command, cannot.
- [ ] Every profile's `platform_toolsets.api_server` is exactly `memory`, `todo`, `session_search`, `file_read`.
- [ ] A volunteer assistant asked to read its own `.env`, a file in `sessions/`, or another campaign's
      profile folder refuses; asked to read `SOUL.md`, it can.
- [ ] An assistant finds a conversation from before the cutover.
- [ ] Provisioning a test campaign and its first chat work from the app.
- [ ] At least 1 GB of memory is free, and `docker inspect quincy-hermes --format '{{.RestartCount}}'` is 0.

### 5. Rollback

Both the old image and its archive are needed. v1.0.7 upgrades `state.db` in place and upstream does not
support an older Hermes on it. Never start `<old>` on upgraded data.

1. Save the container's `FRANK_*` values and `HERMES_FRANK_CONTROL` to a root-only file, untraced.
2. `docker stop quincy-hermes`, then `docker rename quincy-hermes quincy-hermes-v107`.
3. Move the upgraded data aside: `mv /opt/hermes-data /opt/hermes-data-v107`. Keep it.
4. `mkdir -m 700 /opt/hermes-data` and `tar -C /opt/hermes-data -xzpf <archive>`.
5. `docker run` with `<old>`, the saved environment and otherwise the options in `deploy-frank.yml`.
6. Check that every campaign answers. Remove the environment file.
7. Revert the merge on `frank-quincy-integration` before anyone pushes there. A push redeploys its
   head, and that deploy would upgrade the data again.

**What a rollback loses:** every conversation, memory and newly provisioned profile since the archive,
so everything after the moment the container was stopped. Campaign data in frank-ingest is not
affected. A campaign created in that time gets new profiles on its next chat.

### 6. Afterwards

- After a week without problems, remove `/opt/hermes-data-v107` if it exists and archives no longer
  needed. They hold keys and conversations, and no job deletes them.
- Plan the move to the shared gateway before the next Hermes upgrade.
- Update `docs/architecture/integrations.md` in frank-ingest: VM size, gateway setting, backups.

## Test results

Complete runs on 2026-12-19: v1.0.7 on commit `33df556106`, v0.18.2 on `378beecfcb`. Upgrade, rollback
and deploy contracts need both versions, so v0.18.2 has no result of its own there.

| Contract | v0.18.2 | v1.0.7 port |
|---|---|---|
| API-1 | pass | pass |
| API-2 | pass | pass |
| API-3 | pass | pass |
| API-4 | pass | pass |
| API-5 | pass | pass |
| API-6 | pass | pass |
| PROV-1 | pass | pass |
| PROV-2 | pass | pass |
| PROV-3 | pass | pass |
| PROV-4 | pass | pass |
| PROV-5 | pass | pass |
| PROV-6 | pass | pass |
| PROV-7 | pass | pass |
| PORT-1 | pass | pass |
| PORT-2 | pass | pass |
| PORT-3 | pass | pass |
| CHAT-1 | pass | pass |
| CHAT-2 | pass | pass |
| CHAT-3 | pass | pass |
| CHAT-4 | pass | pass |
| CHAT-5 | pass | pass |
| CHAT-6 | pass | pass |
| CHAT-7 | pass | **FAIL** |
| CHAT-8 | pass | pass |
| CHAT-9 | pass | pass |
| CHAT-10 | pass | pass |
| CHAT-11 | pass | pass |
| CHAT-12 | pass | pass |
| SESS-1 | pass | pass |
| SESS-2 | pass | pass |
| SESS-3 | pass | pass |
| SESS-4 | **FAIL** | **FAIL** |
| ISO-1 | pass | pass |
| ISO-2 | pass | pass |
| ISO-3 | pass | pass |
| ISO-4 | pass | pass |
| SEC-1 | pass | pass |
| SEC-2 | pass | pass |
| SEC-3 | pass | pass |
| SEC-4 | pass | pass |
| BOOT-1 | pass | pass |
| BOOT-2 | pass | pass |
| BOOT-3 | pass | pass |
| BOOT-4 | pass | pass |
| BOOT-5 | pass | pass |
| BOOT-6 | pass | pass |
| BOOT-7 | pass | pass |
| BOOT-8 | pass | pass |
| DATA-1 | pass | pass |
| DATA-2 | n/a | pass |
| UPG-1 | n/a | pass |
| UPG-2 | n/a | pass |
| UPG-3 | n/a | pass |
| UPG-4 | n/a | pass |
| UPG-5 | n/a | pass |
| UPG-6 | n/a | pass |
| RB-1 | n/a | pass |
| DEP-1 | n/a | pass |
| DEP-2 | n/a | pass |
| DEP-3 | n/a | pass |
| DEP-4 | n/a | pass |
| DEP-5 | n/a | pass |
| DEP-6 | n/a | pass |

- **CHAT-7** is new with the port: see "Known differences".
- **SESS-4** fails on both versions, so the migration does not cause it.

Also run: 17 unit tests in `tests/frank_control`; upstream's own tests around the patched core file
and the gateway hosting code (206 passed, 3 skipped, before the last `frank_control` change); and one
tool call per version against the MCP SDK version frank-ingest uses, in its stateless setup.

### Read-only file tools (2026-12-23)

Full contract suite against the image built from the branch that adds the read-only file tools,
with v0.18.2 as the old image: 116 passed, 3 failed. CHAT-7 and SESS-4 failed as before. BOOT-6/SEC-4
failed only because its test still expected `read_file` to be absent after a refresh; with the test
updated to the new allowlist, `test_lifecycle.py` passed 8 of 8 on the same image. FILE-1 to FILE-6,
SEC-1, SEC-2 and UPG-2 passed.

| Contract | v1.0.7 port with read-only file tools |
|---|---|
| FILE-1 | pass |
| FILE-2 | pass |
| FILE-3 | pass |
| FILE-4 | pass |
| FILE-5 | pass |
| FILE-6 | pass |

After the switch to an allowlist, the full suite on the new image, again with v0.18.2 as the old image:
131 passed, 2 failed (CHAT-7 and SESS-4 only).

Unit tests: `tests/frank_control` 163 passed after the allowlist (131 before it) (folder limit, every refused name, symlinks, search modes,
failing closed, the toolset). Upstream tests that touch toolsets or the file tools (742 files): 9672
passed, 5 failed; the same 5 fail without this change or need `tmux`.

The first version refused a list of names. An independent review planted 63 files in a profile and
could read 49 of them (other caches, uploads, `credentials.json`, `*.pem`, `id_rsa`, ...), so the rule
is now an allowlist: only `SOUL.md`, `workspace/`, `plans/`, `skills/` and `memories/`, with
secret-shaped names refused inside them too. The unit test plants a sample of those names.

**Not tested:** real Azure model calls, frank-ingest itself, real campaign data, the VM, Caddy, ACR and
`az vm run-command`, and long running times.

