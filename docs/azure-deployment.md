# The frank-control image and its settings

This repository builds the image that runs `frank-control` (`frank_control/app.py`) and the per-campaign profiles it provisions, for the campaign platform `frank-ingest`. It is separate from a personal `~/.hermes` instance; nothing here touches one.

**This repository only builds.** `.github/workflows/deploy-frank.yml` runs on every push to `frank-quincy-integration`, builds that commit and pushes the image with the full commit id as its tag. A tag is written once and never changes: a repeated run finds the image and does nothing. The run that pushed it records the digest in a notice titled `Image digest`; fetch by that digest to get exactly this image. Rolling an image out, going back to an earlier one and everything else about the machines is done from the platform's own repository.

## Why a VM, not a Container App

`HERMES_HOME` has to be on a local disk. On an Azure Files SMB share the SQLite databases of every profile (`state.db`, `response_store.db`, `kanban.db`) failed with `database is locked` and did not recover; `docs/azure-files-smb-blocker.md` has the investigation. So the container runs on a VM, with a directory on its own disk mounted at `/opt/data`.

## What a deploy relies on

- **The container command must keep running:** `sleep infinity`, or `gateway run` with the shared gateway (see `FRANK_SHARED_GATEWAY`). Without one the container starts and exits after about twelve seconds, again and again.
- **`/opt/data` holds all state.** An older version cannot read data that a newer one has upgraded: going back needs the image **and** a copy of the data from before (`docs/hermes-v1.0.7-migration.md`).
- **Settings are environment variables of the container**, `HERMES_*` and `FRANK_*`. Two of them are secrets, so a script that handles them must not trace its commands.
- **`GET /health`** needs no secret and answers as soon as frank-control runs. The assistants come up after that, one after another; each answers `GET /v1/models` on its own port in the container, with its own key.
- **At every container start** `docker/cont-init.d/016-frank-profile-policy` brings the settings in `frank_control/profile_policy.py` into every `frank-*` profile, so a change there reaches existing campaigns with the next deploy.
- **Changes stay compatible for one version**, see `docs/frank-contracts.md`.

## Settings

| Name | Meaning |
|---|---|
| `HERMES_FRANK_CONTROL` | `true` starts frank-control |
| `HERMES_HOME` | `/opt/data` |
| `FRANK_CONTROL_HOST`, `FRANK_CONTROL_PORT` | Where frank-control listens inside the container: `0.0.0.0`, `8910`. Publish the port on the machine's loopback address only, behind a TLS terminator |
| `FRANK_MODEL_PROVIDER`, `FRANK_MODEL_NAME`, `FRANK_MODEL_BASE_URL`, `FRANK_MODEL_API_KEY` | The model. For `azure-foundry` the base URL ends in `/openai?api-version=…`; Hermes appends the API path |
| `FRANK_PROVISION_SECRET`, `FRANK_PROVISION_SECRET_PREVIOUS`, `FRANK_MAX_CAMPAIGNS`, `FRANK_SHARED_GATEWAY` | Below |

**The model name is fixed per profile when the profile is created.** `provision` writes `model.default` into the profile's `config.yaml` and never rewrites it, so another `FRANK_MODEL_NAME` affects new profiles only. For existing ones edit those files first, then recreate the container.

## `FRANK_PROVISION_SECRET`

The bearer secret of every `/frank/*` endpoint, at least 43 characters. The caller holds the same value.

## `FRANK_PROVISION_SECRET_PREVIOUS`

A second bearer that every `/frank/*` endpoint accepts beside `FRANK_PROVISION_SECRET`; optional. It exists for the time in which the caller changes from the old value to the new one, and is removed afterwards. The same rule applies to it: at least 43 characters. An unset, empty or shorter value grants nothing and does not affect the first secret; it also does not stand in for a missing first one, which still gives 503. frank-control logs one line at start when the setting is present: `is set: its value is also accepted`, or `is ignored` when it is too short.

To replace a secret without a refused request: give the host both, the new one as `FRANK_PROVISION_SECRET`; then give the caller the new one and check that it uses it; then remove `FRANK_PROVISION_SECRET_PREVIOUS`. The first and the last step recreate the container.

## `FRANK_MAX_CAMPAIGNS`

How many campaigns this container accepts; optional. Missing or invalid means 7, `0` turns the cap off. It is a container environment variable like the other `FRANK_*` values: set it with `-e` when the container is created. `GET /frank/capacity` (same bearer secret) reports the cap, the used slots, the available memory and the running gateways.

## `FRANK_SHARED_GATEWAY`

Whether this host also runs Hermes's shared host gateway; optional. It serves no campaign assistant: each has a gateway of its own. Missing means off, and so does any value but `1`, `true` or `yes`. It is a container environment variable like the other `FRANK_*` values: set it with `-e` when the container is created, and a deploy carries it over. The deploy reads it to choose the container command:

- **off**: `sleep infinity`. The command only keeps the container up; s6 is process 1 and runs frank-control and the campaign gateways. At container start `hermes_cli/container_boot.py` leaves the shared gateway's slot down, even when the data directory records it as running from an earlier start.
- **on**: `gateway run`, which starts the shared gateway beside them.

The command decides, not the variable: when creating a container by hand, give both. The deploy picks the command that matches the setting. Nothing on disk has to change in either direction.

Only the shared gateway served the **root** profile's (the data directory itself) messaging platforms, its API server on port 8642 and its web app, so those stop with it; Frank uses none of them. Root cron jobs and kanban dispatch do not stop: a campaign gateway picks them up. There are none on a Frank host. Its own log, `logs/gateways/default/`, gets no new lines.

## Refreshing an existing profile

`POST /frank/provision` takes `refresh: true`, which rewrites an existing profile's `SOUL.md`, its MCP `tools.include` and its `platform_toolsets` from what is in this repo, and touches nothing else — not `.env`, not the MCP `x-api-key`, not `model`, not memory or sessions. It is off by default, because frank-ingest's lazy path calls provision on every "not provisioned" error and mints a fresh campaign key each time.

**A prompt change needs no restart. A tool-allowlist change does.** `/frank/chat` builds a fresh agent per request and reads `SOUL.md` off disk each time, so new prompt text is live at once. The MCP tool list is bound when the profile's gateway process starts, so a tool added to `tools.include` stays invisible until that gateway restarts. Straight after a refresh the assistant had the new prompt but answered "the campaign-goal tool isn't available in this session", and the same request succeeded after a restart.

Roll a change out per campaign with:

```
curl -sS -X POST https://<host>/frank/provision \
  -H "Authorization: Bearer $FRANK_PROVISION_SECRET" \
  -H 'Content-Type: application/json' \
  -d '{"campaign_id":"<uuid>","campaign_slug":"<uuid>","mcp_url":"https://<app>/api/mcp","mcp_api_key":"unused-on-refresh","refresh":true}'
```

then, if the tool allowlist changed, restart both of that campaign's gateways:

```
docker exec -e HERMES_NONINTERACTIVE=1 <container> \
  python -m hermes_cli.main -p frank-<uuid>-admin gateway restart
```

Run the curl from inside the container (`docker exec <container> sh -c '...'`) so `FRANK_PROVISION_SECRET` never leaves the host. Note `gateway.pid` under a profile directory is not a reliable liveness signal — the gateways are s6 services, and the file can be stale while the gateway serves. Check liveness with a `/frank/chat` request instead.

**Held time.** A provision runs in a worker thread, one at a time, so other campaigns' chats keep streaming while its gateways start; another provision waits its turn. Each provision response carries `held_seconds`, the total time spent in gateway start and stop (and the multiplexer rescan before a start). The wait for its turn (`queued` below) and the wait for the new gateways to listen are not counted. frank-control logs one line per provision:

```
frank provision: campaign=<uuid> kind=refresh held=14.212s admin=frank-<uuid>-admin:7.031s volunteer=frank-<uuid>-volunteer:7.181s outcome=ok queued=0.000s
```

The line is INFO, or WARNING when `held` is above 20 s. A failed or timed-out start is still counted; `outcome` is `failed:<exception type>`. Read them with `docker logs <container> 2>&1 | grep 'frank provision:'`.
