# Deploying quincy-hermes to Azure

Status: **provisioned and deployed on a VM** (2026-07-11, migrated off Azure Container Apps — see "Why a VM, not a Container App" below). Initial resource creation is a one-off, manually-run `az` command sequence — confirmed with the user before running — while `.github/workflows/deploy-frank.yml` only ever pulls a new image tag onto the already-existing VM.

This deployment runs the `frank-control` service (`frank_control/app.py`) and the per-campaign profiles it provisions, for the Quincy campaign platform (`frank-ingest`). It is still entirely separate from the user's **personal** `~/.hermes` instance — nothing here touches that.

> **Names were rewritten on 2026-09-15.** Everything in this file used to describe the pre-migration deployment: `frank-hermes-vm` in `frank-ingest-rg` (Sweden Central), the `filip-mfmovghf-swedencentral` model resource, and the `frankingestablcr` registry. That VM and that model resource no longer exist — the model resource is deleted **and purged**. Earlier revisions of this file are history, not configuration.

## Why a VM, not a Container App

The original deployment (2026-07-10) was a Container App with `HERMES_HOME` on an Azure Files SMB share. Every Hermes profile's SQLite databases (`state.db`, `response_store.db`, `kanban.db`) hit unrecoverable `database is locked` errors on that mount — see `docs/azure-files-smb-blocker.md` for the full investigation (three distinct locking failure modes, two fixed in Hermes's own WAL-fallback code, the third not fixable at the SQLite-call-site level). The blocker doc's own recommendation was Azure Files **Premium + NFS**, but that needs VNet integration (or a private endpoint) on the Container Apps environment that also hosts `quincy` — a real shared-blast-radius risk.

Moving to a VM sidesteps this entirely: `HERMES_HOME` is a directory on the VM's own local OS disk (`/opt/hermes-data`, bind-mounted into the container at `/opt/data` — same env var, same path, zero app-code changes), a genuine local block device with normal POSIX locking. The VM lives in its own small, dedicated VNet — `quincy-env` is not touched at all.

## What's actually provisioned

- **VM**: `quincy-hermes-vm` in resource group `quincy` (Central US), `Standard_D2als_v7` (2 vCPU / 4 GiB), Ubuntu 24.04 LTS, Premium SSD OS disk (Hermes's per-profile SQLite files are tiny — no separate data disk).
- **Networking**: a dedicated VNet/subnet (`quincy-hermes-vnet`, `10.20.0.0/24`, subnet `default`) and NSG (`quincy-hermes-nsg`), **not** `quincy-env`'s network. Standard-SKU **static** public IP (`quincy-hermes-vm-ip`), fronted by `agent.quincy.run`. NSG allows inbound TCP 443 (the Caddy TLS terminator, see "Network exposure" below) and TCP 22 (SSH) restricted to the operator's own IP.
- **The containers**: `quincy-hermes` (image `quincyacreg.azurecr.io/quincy-hermes:<sha>`, published to `127.0.0.1:8910` only) and `caddy` (official `caddy:2`, `--network host`, config at `/opt/caddy/Caddyfile`, certificates at `/opt/caddy/data`). Both `docker run --restart unless-stopped` — Docker's own restart policy plus `docker.service` starting on boot is the entire supervision story; no extra systemd unit. Env: `HERMES_FRANK_CONTROL=true`, `FRANK_CONTROL_HOST=0.0.0.0`, `FRANK_CONTROL_PORT=8910`, `HERMES_HOME=/opt/data`, `FRANK_MODEL_PROVIDER=azure-foundry`, `FRANK_MODEL_NAME`, `FRANK_MODEL_BASE_URL`, `FRANK_MODEL_API_KEY`, `FRANK_PROVISION_SECRET`.
- **Registry**: `quincyacreg` (`quincyacreg.azurecr.io`), in the same `quincy` resource group.
- **Model/provider**: Azure AI Foundry resource **`quincy-resource`** (resource group `NetworkWatcherRG`, East US), deployment `gpt-5.6-luna` (was `gpt-5.4-mini` until 2026-09-15), reached via Hermes's native `azure-foundry` provider with `FRANK_MODEL_BASE_URL=https://quincy-resource.cognitiveservices.azure.com/openai?api-version=2025-04-01-preview`. Hermes appends the API path itself. The same resource and the same key also serve `quincy`'s own Azure OpenAI calls **and** its Azure Speech calls — see "Rotating keys" below, because that coupling is not obvious and makes a key rotation wider than it looks.
- **GitHub OIDC**: Azure AD app registration `quincy-hermes-deploy` (appId `b4228de9-96c1-4257-a68e-217063fc6723`), holding **Virtual Machine Contributor scoped to just the `quincy-hermes-vm` resource** — needed for `az vm run-command invoke`, which is how `deploy-frank.yml` ships new images — plus `AcrPush` on `quincyacreg`. Repo secrets `AZURE_HERMES_CLIENT_ID`/`AZURE_TENANT_ID`/`AZURE_SUBSCRIPTION_ID` on `FilippTrigub/hermes-agent`. **No model key or provision secret is a GitHub secret** — see below.

## Where the configuration actually lives

Two things surprise people, and both have cost real debugging time:

1. **The container's env vars exist only inside the running container.** There is no `.env` file on the VM and no GitHub secret holding `FRANK_MODEL_API_KEY` or `FRANK_PROVISION_SECRET`. `deploy-frank.yml` carries them forward by reading them back out of the running container with `docker inspect` (see "Deploying new images"). To add, change or remove one, leave a change file on the VM for the next deploy: see "Changing a setting" below.
2. **The model name is pinned per profile at provision time.** `frank_control/app.py` writes `model.default` into each profile's `/opt/hermes-data/profiles/frank-<campaign-uuid>-{admin,volunteer}/config.yaml` when the profile is created, and `provision` short-circuits on `profile_exists`, so it is **never rewritten**. Changing `FRANK_MODEL_NAME` on the container therefore affects only *newly provisioned* profiles; existing campaigns keep the model they were created with until those files are edited. Edit the profile files first, then recreate the container — the per-profile gateways run inside it, so that ordering costs one restart instead of two. (`/opt/hermes-data/config.yaml`, the root one, is Hermes's own base default and is **not** a frank profile — leave it alone.)

## Network exposure

`frank_control` is reachable at **`https://agent.quincy.run`** only. A Caddy container on the
VM (`--network host`) terminates TLS with a Let's Encrypt certificate and reverse-proxies to
the hermes container, which publishes to **`127.0.0.1:8910`** and is not reachable from
outside the host. `quincy-hermes-nsg` allows 443 and SSH from the operator's IP; the old
`allow-8910` rule is gone. Access control is still the `FRANK_PROVISION_SECRET` bearer auth
in `frank_control/app.py`, but it is no longer the *only* thing standing between the internet
and the control API, and the secret no longer crosses the wire in cleartext.

Details worth keeping:

- **The certificate is for `agent.quincy.run`, not an Azure DNS label.** `cloudapp.azure.com`
  has been removed from the Public Suffix List, so Let's Encrypt buckets `*.cloudapp.azure.com`
  under `azure.com` — a rate-limit pool shared with every Azure tenant, and a renewal failure
  nobody here could control. A domain we own avoids that entirely.
- **TLS-ALPN-01 on 443, HTTP-01 disabled.** Port 80 never has to be opened. If you ever close
  443, renewal stops — but the service is already unreachable at that point, so it is not a
  hidden failure.
- **Certificates live on the host** at `/opt/caddy/data`, bind-mounted into the container, so
  they survive `docker rm` and reboots.
- **`-p 127.0.0.1:8910:8910` lives in `deploy-frank.yml`.** The deploy recreates the container
  from scratch every run, so without it the next deploy would republish on `0.0.0.0` and
  silently reopen the hole. `FRANK_CONTROL_HOST` stays `0.0.0.0` — that is uvicorn's bind
  address *inside* the container, and changing it breaks `docker-proxy`.
- **The NSG source range is still `*` on 443.** `quincy-env` is a Consumption-plan Container
  Apps environment with no VNet integration, and `quincy`'s egress measures 160+ addresses
  across unrelated /16s, so there is no bounded set to scope to. Narrowing it needs a
  VNet-integrated environment, which cannot be done in place.

## Deploying new images

`deploy-frank.yml` (triggered on pushes to `frank-quincy-integration`): `docker buildx build --push` builds and pushes the image, and the run records the image's digest in a notice titled `Image digest`. Then a step runs `az vm run-command invoke --command-id RunShellScript` against the VM. That remote script reads the **currently-running container's own** `HERMES_*`/`FRANK_*` env vars via `docker inspect`, then `docker pull`s the new image and recreates the container with the same env vars — so no secret values are ever passed through GitHub Actions. Requires the container to already be running (true after the one-off initial `docker run` below).

Before recreating the container it archives `/opt/hermes-data` to `/opt/hermes-backups/<time>-<old tag>.tgz` with the container stopped, and afterwards it waits for `/health`; the job fails unless the script prints `FRANK_DEPLOY_OK`. Since Hermes v1.0.7 the previous image is a rollback **only together with that archive** (`docs/hermes-v1.0.7-migration.md`). The archives hold keys and conversations, and nothing deletes them.

At every container start, `docker/cont-init.d/016-frank-profile-policy` brings the settings in `frank_control/profile_policy.py` into every `frank-*` profile, so a change there reaches existing campaigns with the next deploy.

Two hazards are load-bearing in that script, both learned the hard way:

- **Shell tracing must stay off around `docker run`.** The script runs under `set -euxo pipefail`, and `set -x` echoes the fully expanded command line — including `FRANK_PROVISION_SECRET` and `FRANK_MODEL_API_KEY` — to stderr, which `az vm run-command invoke` returns in its JSON and GitHub prints into the workflow log. **This repository is a public fork, so every run before 2026-09-15 published both values.** Both were rotated on 2026-09-15 and the `docker run` is now wrapped in `set +x` / `set -x`. Do not widen that window, and do not add tracing to any command that touches the env array.
- **The container args must name a command that keeps running:** `sleep infinity`, or `gateway run` on a host with the shared gateway (see `FRANK_SHARED_GATEWAY` below). The deploy picks one; a manual `docker run` must end with it. Without args the container starts and exits in about twelve seconds, forever, under the restart policy (observed live 2026-07-21).

### Changing a setting

A deploy carries every `HERMES_*`/`FRANK_*` value of the running container over. To add, change or remove one, write `/opt/hermes-env-changes` on the VM (root, mode 600). The next deploy applies it once and deletes it after the new container has started:

- `NAME=value` adds the setting or replaces its value. The value is everything after the first `=`, taken literally: no quotes, no expansion.
- `NAME` alone removes the setting.
- One change per line, no blank lines or comments. A malformed line stops the deploy before anything is touched, and keeps the file.

1. Build the script locally in a private directory in RAM, so that no value is on a command line or in the shell history:

   ```bash
   umask 077; d=$(mktemp -d -p /dev/shm)
   {
     echo '#!/bin/bash'
     echo 'set -eu; umask 077; rm -f -- "$0"'
     echo "cat > /opt/hermes-env-changes <<'CHANGES'"
     echo 'FRANK_MAX_CAMPAIGNS=8'                                # add or replace
     printf 'FRANK_PROVISION_SECRET=%s\n' "$(cat "$d/new")"       # a secret: from a file, printf is a builtin
     echo 'FRANK_SHARED_GATEWAY'                                 # remove
     echo CHANGES
     echo "grep -c . /opt/hermes-env-changes"
   } > "$d/script.sh"
   ```

   Keep only the lines you need.
2. Send it. It prints the number of changes, never a value:

   ```bash
   az vm run-command invoke -g quincy -n quincy-hermes-vm --command-id RunShellScript \
     --scripts @"$d/script.sh" --query 'value[0].message' -o tsv
   rm -r "$d"
   ```
3. Deploy: push to `frank-quincy-integration`, or start `deploy-frank.yml` by hand to redeploy the same commit. Its log says `applied the setting changes`.
4. Check the names (not the values) on the VM: `docker inspect quincy-hermes --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -o '^FRANK_[A-Z_]*'`.

To undo before the deploy, delete the file. Afterwards, send a second change file with the old values and deploy again. Every deploy restarts the assistants, which come back one after another.

## Initial VM bootstrap (one-off, already done)

A Custom Script Extension (secrets passed via `--protected-settings`, encrypted at rest, never in plain custom-data) installed Docker, created `/opt/hermes-data` (root-owned, `0700`), logged into the ACR, and ran the initial `docker run` with the full env var set above.

## Operator access

`az vm run-command invoke` is currently the **only** working channel onto this box. The SSH key named in earlier revisions of this document (`~/.ssh/frank-hermes-vm`) is from the pre-migration VM and **no longer authenticates** — `Permission denied (publickey)`, confirmed 2026-09-15. TCP 22 is reachable and sshd answers, so the NSG rule and the operator source IP are fine; only the key is stale. Restoring a working key (`az vm user update --ssh-key-value`) is a prerequisite for any change window where you might need to debug interactively, because `run-command` runs as root, non-interactively, and returns output only after the script exits.

## `FRANK_PROVISION_SECRET`

The shared bearer secret gating every `/frank/*` endpoint of `frank_control`. `frank-ingest` must hold the **same** value as its own `HERMES_CONTROL_SECRET` env var (a secret reference to `hermes-control-secret` on the `quincy` Container App) to call `/frank/provision` and `/frank/chat`.

Not committed anywhere. Read it from the running container with `docker inspect quincy-hermes --format '{{range .Config.Env}}{{println .}}{{end}}' | grep '^FRANK_PROVISION_SECRET='` — never through a traced shell. Rotated 2026-09-15 (see above); the current value is 64 characters.

## `FRANK_PROVISION_SECRET_PREVIOUS`

A second bearer that every `/frank/*` endpoint accepts beside `FRANK_PROVISION_SECRET`; optional. It exists for the time in which the caller changes from the old value to the new one, and is removed afterwards. The same rule applies to it: at least 43 characters. An unset, empty or shorter value grants nothing and does not affect the first secret; it also does not stand in for a missing first one, which still gives 503. frank-control logs one line at start when the setting is present: `is set: its value is also accepted`, or `is ignored` when it is too short.

## `FRANK_MAX_CAMPAIGNS`

How many campaigns this container accepts; optional. Missing or invalid means 7, `0` turns the cap off. It is a container environment variable like the other `FRANK_*` values: set it with `-e` when the container is created or later as in "Changing a setting", and every later deploy carries it over. `GET /frank/capacity` (same bearer secret) reports the cap, the used slots, the available memory and the running gateways.

## `FRANK_SHARED_GATEWAY`

Whether this host also runs Hermes's shared host gateway; optional. It serves no campaign assistant: each has a gateway of its own. Missing means off, and so does any value but `1`, `true` or `yes`. It is a container environment variable like the other `FRANK_*` values: set it with `-e` when the container is created, and every later deploy carries it over. The deploy reads it to choose the container command:

- **off**: `sleep infinity`. The command only keeps the container up; s6 is process 1 and runs frank-control and the campaign gateways. At container start `hermes_cli/container_boot.py` leaves the shared gateway's slot down, even when the data directory records it as running from an earlier start.
- **on**: `gateway run`, which starts the shared gateway beside them.

The command decides, not the variable: when creating a container by hand, give both. To switch a host, change the setting as in "Changing a setting"; the deploy picks the matching command and later deploys keep both. Nothing on disk has to change in either direction.

Only the shared gateway served the **root** profile's (`/opt/hermes-data` itself) messaging platforms, its API server on port 8642 and its web app, so those stop with it; Frank uses none of them. Root cron jobs and kanban dispatch do not stop: a campaign gateway picks them up. There are none on a Frank host. Its own log, `logs/gateways/default/`, gets no new lines.

## Rotating keys

- **`FRANK_PROVISION_SECRET`**: three steps, during which the host always accepts the value the caller sends.
  1. Change file with `FRANK_PROVISION_SECRET=<new>` and `FRANK_PROVISION_SECRET_PREVIOUS=<old>`, then deploy. The host accepts both.
  2. Give the caller the new value and check that it uses it.
  3. Change file with the bare line `FRANK_PROVISION_SECRET_PREVIOUS`, then deploy. The old value is refused from here on.

  Each deploy restarts the assistants, so do both steps together with deploys that are due anyway, unless the old value has to go at once.
- **`FRANK_MODEL_API_KEY`**: this is a key on `quincy-resource`, and **the same key also backs `quincy`'s `AZURE_OPENAI_API_KEY` and its `AZURE_SPEECH_KEY`** — one Container App secret, `azure-openai-key`, referenced by both. Regenerating it therefore breaks the assistant, CSV parsing, report summaries **and** voice output together. Rotate via the unused second key: regenerate `Key2`, point the Container App secret and this container at it, verify, and only then regenerate `Key1`.

## What's deliberately NOT automated

- Initial VM/network/NSG creation and the first `docker run` — one-off, human-confirmed.
- Key and secret rotation — manual and coordinated across both sides, per "Rotating keys" above.
- Rewriting an existing profile's **model** — `provision` short-circuits on `profile_exists`, and the refresh below deliberately leaves `model` alone, so a model change still reaches existing campaigns only by editing those files directly.

**The prompt and the tool allowlist are no longer in that list.** `POST /frank/provision` takes `refresh: true`, which rewrites an existing profile's `SOUL.md`, its MCP `tools.include` and its `platform_toolsets` from what is in this repo, and touches nothing else — not `.env`, not the MCP `x-api-key`, not `model`, not memory or sessions. It is off by default, because frank-ingest's lazy path calls provision on every "not provisioned" error and mints a fresh campaign key each time.

**A prompt change needs no restart. A tool-allowlist change does.** `/frank/chat` builds a fresh agent per request and reads `SOUL.md` off disk each time, so new prompt text is live at once. The MCP tool list is bound when the profile's gateway process starts, so a tool added to `tools.include` stays invisible until that gateway restarts. Verified on the real service on 2026-09-16: straight after a refresh the assistant had the new prompt but answered "the campaign-goal tool isn't available in this session", and the same request succeeded after a restart.

Roll a change out per campaign with:

```
curl -sS -X POST https://agent.quincy.run/frank/provision \
  -H "Authorization: Bearer $FRANK_PROVISION_SECRET" \
  -H 'Content-Type: application/json' \
  -d '{"campaign_id":"<uuid>","campaign_slug":"<uuid>","mcp_url":"https://app.quincy.run/api/mcp","mcp_api_key":"unused-on-refresh","refresh":true}'
```

then, if the tool allowlist changed, restart both of that campaign's gateways:

```
docker exec -e HERMES_NONINTERACTIVE=1 quincy-hermes \
  python -m hermes_cli.main -p frank-<uuid>-admin gateway restart
```

Run the curl from inside the container (`docker exec quincy-hermes sh -c '...'`) so `FRANK_PROVISION_SECRET` never leaves the VM. Note `gateway.pid` under a profile directory is not a reliable liveness signal — the gateways are s6 services, and the file read stale for every profile while all eight were in fact serving. Check liveness with a `/frank/chat` request instead.

**Held time.** A provision runs in a worker thread, one at a time, so other campaigns' chats keep streaming while its gateways start; another provision waits its turn. Each provision response carries `held_seconds`, the total time spent in gateway start and stop (and the multiplexer rescan before a start). The wait for its turn and the wait for the new gateways to listen are not counted. frank-control logs one line per provision:

```
frank provision: campaign=<uuid> kind=refresh held=14.212s admin=frank-<uuid>-admin:7.031s volunteer=frank-<uuid>-volunteer:7.181s outcome=ok queued=0.000s
```

The line is INFO, or WARNING when `held` is above 20 s. A failed or timed-out start is still counted; `outcome` is `failed:<exception type>`. `queued` is the wait for earlier provisions. Read them with `docker logs quincy-hermes 2>&1 | grep 'frank provision:'`.
