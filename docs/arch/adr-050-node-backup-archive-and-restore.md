# ADR-050: Node backup archive and restore — a stop-all archive with a settings surface and a REST contract

## Title

Node backup archive and restore — the worker archives the node's service data
and configuration into one rotated archive per run, with every service stopped
for the duration and restarted in batches; the scope lives in the worker's
settings, the trigger lives in the Streamlit UI and the REST API.

## Status

Accepted (Gen, 2026-11-29). Round 2 of the plan for task `t-6zg9rq`; the
round-1 design — a per-service `data:` block with per-store consistency —
was rejected at the plan gate. This ADR supersedes that design.

Round 3 of the plan added the **ownership work** (§9): the worker's
bind-mount targets are created by the worker, and the archive never dies on
a path it cannot read. The nine gate decisions of 2026-11-29 stand
unchanged; the scope model, the archive shape and the surfaces are the
round-2 ones.

## Context

The worker runs data-bearing services declaratively: `vaultwarden` (every
password, in a SQLite database under `$data_dir/data`), `paperless` (a
Postgres index plus a media tree, in a three-container compose stack), and
more to come. A node loss or a bad container reinstall loses that state, and
nothing in the worker records what the node's data *is*.

### What the node actually holds

Every service the worker manages owns three worker-side directories, scoped by
the service slug (`ServiceRegistry._context_for_name`,
`genesis_worker/registries.py`):

| Root | Holds |
|---|---|
| `<data_dir>/<slug>` | the service's data — this is where the bind-mount targets live (`vaultwarden` → `$data_dir/data`, `paperless` → `$data_dir/db`, `$data_dir/media`, `$data_dir/redis`) |
| `<config_dir>/<slug>` | the service's config; the per-service override sidecars live in the sibling `<config_dir>/services/<name>.overrides.json` (named after the service's registered name) |
| `<state_dir>/<slug>` | the service's state — the persistent auth token (`vaultwarden`'s `admin_token`), the paperless signing key (which *is* bind-mounted into the container), the rendered `compose/docker-compose.yml` (mode 0600, holds the database password), and the recorded image selection |

Two things sit outside a service's own directories but are still consumed by
containers: the **model vault** (`<vault>/huggingface/hub`, 226 GB, shared
fleet-wide) and the **media vault** (`<media_vault_path>`). Both are mounted
*into* containers from outside, so neither is covered by archiving the
service's own directories — which is the desired outcome for the model cache.

### Who owns the service directories

A service's data directory is not created by the worker. For the **compose**
kind it is created by **the Docker daemon**, and the daemon creates it as
**root**:

- `ComposeService._ensure_volume_dirs()` (`utils/services/compose_service.py`)
  walks `config.extra_volumes` — the spec's top-level `volumes:` block. The
  shipped compose specs declare their mounts **in the compose template**, not
  in a top-level block, so `extra_volumes` is empty and the method is a
  no-op. (`paperless.yaml` says so in its own header.)
- `docker compose up` then creates every missing bind-mount source as
  `root:root 0755` — the whole missing chain, not just the leaf. Measured on
  a node: a compose file with `- <tmp>/hostdir/sub:/data` left `<tmp>/hostdir`
  as `root:root` and `<tmp>/hostdir/sub` as `999:root`, with a `dump.rdb`
  inside that the host user could not even delete.
- The container then writes into the mount as whatever uid the image runs as.
  Every shipped image has **no `USER` directive** — `docker image inspect`
  reports `User=[]` for `immich-server`, `immich-machine-learning`, the immich
  postgres, `valkey/valkey`, `paperless-ngx` and `rommapp/romm` — so they all
  start as root. The **docker** kind was fixed on 2026-09-16 (`dbd8a23`,
  "pre-create bind-mount targets as host user before container start"); the
  **compose** kind never was.

Two consequences the backup has to live with:

- a **root-owned file** the worker cannot read. The machine-learning
  container's HuggingFace cache is written through a temporary file, so its
  metadata lands at mode `0600` — the worker gets `EACCES` on it, and the
  archive build dies there.
- a **root-owned directory** the worker cannot even list. A postgres cluster
  is `0700` and owned by the image's `postgres` uid 999 — and `os.walk`
  swallows that error, so the directory vanishes from the archive
  **silently**.

The docker-kind services are readable in practice (their files land at
`0644`), and the data that matters most — vaultwarden's SQLite database — is
readable. The postgres clusters are not.

### What the worker knows about stopping and starting services

The worker owns the whole lifecycle, per kind:

- **docker** — `DockerContainer.stop()` → `docker stop` (SIGTERM, grace, SIGKILL).
- **compose** — `DockerComposeStack.down()` → `docker compose down` (removes the containers and the network, keeps named volumes).
- **uv** — `TmuxProcess.send_interrupt()` → SIGINT, wait `graceful_stop_timeout_s`, then `kill()`.

`InferenceService.stop()` / `.start()` / `.is_running()` are the ABC surface
every kind implements. The worker is the only thing that can quiesce a node
*properly*, and it can do it for services a container tool cannot see at all
(the uv/toolkit services run in tmux, not in docker).

### The surfaces the operator has

The worker's own Streamlit UI (`:8501`) is where the operator configures the
worker today — `genesis_worker/ui/settings.py` renders the framework knobs,
the user-override editor and a status block. The worker's FastAPI
(`:20985`) is the machine surface: read-only by design (ADR-033), with a
scoped write departure for service control (ADR-038).

**There is no CLI.** The worker-side CLI (`genesis_worker/cli/`) is obsolete
and is being removed (t-6frelr, 2026-11-23); the toolkit CLI is on the same
retirement path. Any new surface must be the UI or the API.

### The two tools Gen asked us to explore

- **Nautical backup** (`Minituff/nautical-backup`) — an rsync-based companion container. It discovers containers through the docker socket, stops each one before the backup (`nautical-backup.stop-before-backup`, default true) and restarts it after; it groups containers so a stack stops and starts as a unit (`nautical-backup.group`); it keeps **N** dated destination folders (`NUMBER_OF_BACKUPS_TO_KEEP`); it has a cron schedule, a dashboard and a REST API (FastAPI, Basic auth `admin`/`password` by default). It has **no remote destination** (NFS only) and **no restore command**.
- **docker-volume-backup** (`offen/docker-volume-backup`) — a Go companion container. It archives whatever is mounted under `/backup` inside its own container into one `backup-<timestamp>.tar.gz` per run; it stops containers during the backup via the `docker-volume-backup.stop-during-backup` label; it rotates by **age** (`BACKUP_RETENTION_DAYS`) with a pruning-prefix rule; it pushes to S3 / WebDAV / Azure / Dropbox / Google Drive / SSH; a manual run is `docker exec <container> backup`. It has **no restore command** and **no HTTP API**.

Neither works only with named volumes — both archive whatever path they are
pointed at, and a bind mount is a path. But neither can be dropped in as-is,
for reasons that are structural rather than cosmetic (§10).

### Accepted limitations (Gen, 2026-11-23)

- **No per-database-type consistency.** No `pg_dump`, no `sqlite .backup`.
  A backup is not zero-downtime; the services are stopped for its duration.
- **Backup cannot cover non-container-volume data.** Whatever lives outside
  the worker's service directories and outside the explicitly opted-in extra
  paths is not archived.
- **The media and model vaults are too large for regular backup.** They are
  an opt-in or ad-hoc invocation option.
- **No CLI.** The worker-side CLI code path is retired.

### Forces

- **The archive must be one file.** The operator downloads "backup archives",
  and the rotation keeps "a certain number of backups". A per-service tree
  (nautical's rsync layout) is a directory, not a file.
- **One quiesce window.** The services are stopped, the archive is built, the
  services are resumed. A per-service archive would need one window per
  service, and the services would have to be stopped and restarted N times.
- **The worker owns the lifecycle.** The stop/start, the graceful timeout and
  the restart order are the worker's; a container tool cannot stop the uv
  services and cannot honour the worker's own start semantics.
- **The restart must be batched.** "Restarting in batches so the underlying
  server is not overwhelmed" — the batch size is a setting.
- **The scope is a setting, not a spec block.** Gen asked for "a part in the
  settings section of the worker-side Streamlit UI where Gen can view the
  backup status and change the settings (what is backed up, how many snapshots
  to keep)".
- **Restore never silently destroys.** "The data is swapped with the content
  in the archive" — the swap must be reversible until it is confirmed good.
- **The API is a job surface.** A backup run stops and restarts every
  service; it takes minutes. It cannot be a synchronous request.
- **The worker's state files are the precedent.** `enabled_services.yaml` and
  `port_allocations.yaml` (atomic write, mode 0600, an `flock` on a sibling
  lock file because the worker is two processes) are the layout to mirror.

## Decision

We will add a **node backup subsystem** to the worker: one archive per run,
covering the node's service data / config / state, built while every service
is stopped, rotated by count, and restorable from the UI or the API.

### 1. The unit is one node archive

A run produces exactly one file:

```
<backup_path>/backup-<YYYY-MM-DD>T<HH-MM-SS>.tar.gz
```

The name format is docker-volume-backup's (`BACKUP_FILENAME`), the archive is
one gzip-compressed tar (docker-volume-backup's shape), and the internals
mirror its "one directory per mounted thing" layout — one directory per
service, holding that service's three roots:

```
backup-2026-11-23T14-30-00.tar.gz
  manifest.json            # run metadata, the scope, the file index with sha256
  data/<slug>/…            # <data_dir>/<slug>/…
  config/<slug>/…          # <config_dir>/<slug>/…
  config/services/<name>.overrides.json   # the per-service override sidecar
  state/<slug>/…           # <state_dir>/<slug>/…
  extras/<n>/…             # the opted-in extra paths (vaults, operator paths)
```

One archive, not one per service: the quiesce window is node-wide, the
rotation counts archives, and the download is a single file.

**The node-level state files are not archived.** `enabled_services.yaml`,
`port_allocations.yaml` and `catalog.json` live in the worker's *global*
state dir and are the worker's live bookkeeping — which services the operator
has enabled, which host ports are allocated, what the model catalog holds.
Restoring them would fight the live state rather than restore it (an
allocation registry from three weeks ago against today's service set). They
are excluded, and the scope is per service.

### 2. The scope is derived from the registry, narrowed by settings

The **default scope** is every enabled service's data, config and state
directories, taken from the service registry — no per-service declaration, no
change to any of the twenty shipped specs. The scope entries are:

| Entry | Source | Notes |
|---|---|---|
| `data/<slug>` | `<data_dir>/<slug>` | the service's data — where the bind-mount targets live |
| `config/<slug>` | `<config_dir>/<slug>` | the service's config dir |
| `config/services/<name>.overrides.json` | the per-service override sidecar | a file, not a directory; the file is named after the service's registered name (`llama_swap.overrides.json`) |
| `state/<slug>` | `<state_dir>/<slug>` | the persistent token / signing key / rendered compose file |

The **settings** narrow it:

| Setting | Default | Meaning |
|---|---|---|
| `backup.services.include` | every enabled service | which services are archived |
| `backup.services.exclude` | empty | services to leave out |
| `backup.include_paths` | empty | extra paths to add (absolute) |
| `backup.exclude_globs` | `**/installs/**`, `**/cache/**`, `**/*.log`, `**/ml-cache/**` | paths to leave out — **added to** the built-ins, never replacing them |
| `backup.include_vaults` | `false` | add the model vault and/or the media vault (ad-hoc) |
| `backup.keep` | `7` | how many archives to keep (rotation) |
| `backup.restart_batch` | `2` | how many services to restart at a time |
| `backup.stop_timeout_s` | `30` | grace period per service stop |

The built-in excludes matter: `<data_dir>/<slug>/installs/` holds the
installed binaries (reinstallable, and restoring them would roll the service
back to an old build), and `cache/` and `*.log` are disposable. `ml-cache/` is
the container's own model cache (~2 GB per node, re-downloadable) — it is
skipped **by name**, not by accident.

The built-in excludes are **always applied**; the operator's list is *added*
to them, never replaces them. A pattern ending in `/**` excludes the
directory itself, so the excluded subtree is never read at all.

The patterns are **path globs**: `**/` matches zero or more path segments, so
`**/cache/**` matches `cache/x` as well as `data/svc/cache/x`. The first
implementation used `fnmatch`, where `**/` cannot match a leading segment —
the built-ins silently did not apply to a top-level `cache/` or `installs/`.

The vaults are opt-in because they are large (the model vault is 226 GB) and
because the model cache is shared fleet-wide — it is not this node's state.
The opt-in is per invocation, so an ad-hoc "back up the media vault too" is a
checkbox on the trigger, not a standing configuration change.

### 3. The flow: stop everything, archive, rotate, restart in batches

**Backup run** (the whole sequence is one job):

1. Take the node backup lock (`flock` on `<state_dir>/backups.lock`).
2. Resolve the scope → the list of paths to archive.
3. **Preflight**: audit the scope — which entries exist, who owns them, and
   whether the worker can read them. The findings go into the run report and
   the UI *before* anything is stopped: "3 path(s) under `data/immich` cannot
   be read (owned by root) and will not be archived".
4. Record which services are running.
5. Stop every running service, in reverse registration order, each with the
   configured grace period. A service that refuses to stop aborts the run:
   the already-stopped services are restarted and the run reports the failure.
6. Build the archive into a temporary file in `<backup_path>` (the payload
   plus the `manifest.json` file index with a sha256 per file). **A path the
   worker cannot read never fails the run**: an unreadable file is skipped,
   an unreadable directory is recorded, and both are listed in the manifest's
   `skipped` array and in the run report. The archive is still verified and
   published; the report marks it **incomplete**.
7. Verify: re-read the archive, confirm every file in the index is present
   with the recorded digest. A mismatch fails the run — the temporary file is
   removed and nothing is rotated.
8. Rename the temporary file into place (atomic).
9. Rotate: keep the newest `keep` archives, delete the rest. Only files
   matching the backup name pattern are eligible (docker-volume-backup's
   pruning-prefix rule) so a hand-placed archive in the same directory
   survives.
10. Restart the services that were running, **in batches of
    `restart_batch`**, waiting for each batch to report ready before starting
    the next.
11. Write the run report (what was stopped, what was archived, the size, the
    verification result, what was restarted, what failed, and what could not
    be read).

The archive is built with Python's `tarfile` (stdlib) — no new dependency,
hermetic-testable, and it records uid/gid/mode.

**Restore**:

1. Take the lock.
2. Validate the archive: open it, read `manifest.json`, confirm it is a
   backup archive (and that the host it was taken on matches, unless
   overridden).
3. Extract into a scratch directory beside the archives.
4. Record which services are running; stop them all, as in a backup.
5. **Swap** the scope entries the archive covers: for each entry, move the
   live path aside to `<path>.restore-backup-<timestamp>` and move the
   extracted path into place. Entries the archive does not cover are left
   alone and reported.
6. **Carry the excluded paths over.** The archive holds what it archived;
   what it *excluded* — the installed binaries (`**/installs/**`), the
   cache, the logs — was never in it, so the live tree's copy is moved
   out of the aside into the restored tree. Without this a restore would
   leave a uv service with no binary at all. The carried paths are named
   in the run report.
7. Restart the services in batches.
8. On success, remove the aside copies. On a failed restart, **keep** them
   and report exactly where they are — a restore that breaks the node must
   not also destroy the state it was restoring over.

The restore never overwrites silently: the UI asks for an explicit
confirmation that names the roots and their current sizes, and the API
requires an explicit `confirm=true`.

An archive that recorded skipped paths is restored **with the gaps named**:
the UI's confirmation lists them, the report repeats them, and the API's
`confirm=true` is the acknowledgement. A restore never silently replaces live
data with an archive that is missing part of it.

A root-owned live directory does not stop the swap — renaming a directory
needs write permission on its *parent*, which the worker owns — but it does
stop two things: the **carry-over** of the excluded paths (the worker cannot
list the aside, so the installed binaries would not come back with the
restored tree) and the **removal** of the pre-restore copy. Both are
reported.

### 4. The state lives beside the other node state files

```
<state_dir>/backups.yaml       # the archive index + the last run's report
<state_dir>/backups.lock       # the flock file (sibling, not the registry)
<backup_path>/backup-*.tar.gz  # the archives
```

`backups.yaml` mirrors `port_allocations.yaml`'s shape and discipline — a
YAML file in the worker's global state dir, written atomically (sibling
`.tmp` + `os.replace`), mode `0600`, mutated under an exclusive `flock` on
the **sibling** lock file with a re-read inside the lock. The lock is a
sibling because the registry is written by atomic rename, which swaps the
inode; a lock held on the old inode would not exclude the next writer. The
worker is two processes (UI + API) and either can start a run.

The archives themselves live in a **new configurable directory**,
`PathsSettings.backup_path`, resolved like the model vault and the media
vault (`resolved_backup_path`, defaulting under the worker's data dir). The
archives hold secrets — the vaultwarden admin token, the paperless database
password — so the directory is `0700` and every archive is `0600`.

### 5. The surfaces: the Settings UI section and the REST API

**UI — a "Backup" section inside the Settings page** (`genesis_worker/ui/settings.py`),
not a separate nav page: Gen asked for "a part in the settings section".

- *Status*: the last run's outcome and size, the number of archives kept, the
  archives table (name, size, created, verified), and a live progress block
  for an in-flight job (a `st.fragment(run_every=…)` — the pattern the
  dashboard's system strip already uses).
- *Settings*: the archive location, `keep`, `restart_batch`, the grace
  timeout, a per-service include table, the extra include paths, the extra
  exclude globs, and the vault opt-in checkboxes.
- *Actions*: **Back up now** (behind a warning panel that names the services
  that will be stopped), per-archive **Download** and **Restore** (Restore
  behind a serious-warning confirmation), and **Restore from a file** (an
  uploader).

**API — the same operations, job-based** (the contract lives in
`docs/notes/node-backup-contract.md`, mirroring
`docs/notes/orchestrator-service-control.md`):

```
GET    /v1/backups                       → status: settings, archives, last report, in-flight job
GET    /v1/backups/archives              → the archive list
GET    /v1/backups/archives/{name}/download  → the archive bytes (application/gzip)
POST   /v1/backups                       → start a backup run → 202 {job_id}
POST   /v1/backups/restore               → restore a stored archive → 202 {job_id}
POST   /v1/backups/restore/upload        → restore an uploaded archive → 202 {job_id}
GET    /v1/backups/jobs/{job_id}         → the job's state, progress log and report
```

The write endpoints are a deliberate, scoped departure from ADR-033's
read-only posture, in the same spirit as ADR-038's service-control endpoints,
and they inherit the same Tailscale-only network gate. The contract exists so
a cluster-wide backup can later be triggered from the orchestrator's UI
without a second design.

### 6. The archive is the unit of transfer

An archive is a single file, so "push it to a destination" is a one-file
copy: `rclone copy`, an S3 `PUT`, an `scp`. The off-node push is **not** in
this ADR — the destination's security posture is Gen's to decide — but the
archive's shape is chosen so that adding it is a copy, not a redesign. The
same is true of the schedule: the API's `POST /v1/backups` is one request,
which a systemd timer can make later.

### 7. Named volumes: the future agent sandbox

The archive is built from **host paths**, because that is what the worker's
layout is. A **named docker volume** is not a path the worker can read: its
data lives under `/var/lib/docker/volumes/<name>/_data`, which is root-owned.

The future agent sandbox (a docker sandbox whose working directory is inside
a volume) makes named volumes a first-class case. The mechanism accommodates
it without a redesign:

- a volume's payload is captured by a **helper container** —
  `docker run --rm -v <volume>:/backup:ro <image> tar -C /backup -cf - .` —
  whose stdout the worker folds into the archive. The worker already shells
  out to docker; this needs no new privilege and no root.
- the scope model already distinguishes "paths the worker reads" from "paths
  a helper produces", so a volume is one more entry in the plan, not a new
  concept.

This ADR does not implement the volume path — the sandbox does not exist yet
— but it fixes the archive format and the scope model so the sandbox can be
added without changing either.

### 8. The tools: what we take, and what we do not adopt

Neither tool is adopted as a runtime dependency. The reasons are structural:

- **Two configuration surfaces.** Both tools carry their own retention, their
  own schedule and their own credentials. Gen asked for the settings to live
  in the worker; a companion container would give the operator a second,
  conflicting place to configure the same thing.
- **Two schedules.** Both tools run their own cron. A backup the worker does
  not know about is a backup the worker cannot report, rotate or verify.
- **No restore.** docker-volume-backup's documented restore is "untar and
  `docker cp` by hand"; nautical has none. The restore is the part Gen asked
  for, so it would be ours anyway.
- **A second API (nautical).** Its REST API brings its own Basic-auth
  posture (`admin`/`password` by default) next to the worker's
  Tailscale-gated API.
- **A layout that fights ours.** Nautical's convention is
  `<source>/<container-name>`; the worker's unit is the *service*, and a
  compose stack's three containers share one service directory.
- **A double stop.** The worker stops the services (it can stop the uv ones,
  which no container tool can); a tool that then stops the same containers
  again races with the worker's own stop and restart.

What we take from them, deliberately:

| From | What |
|---|---|
| docker-volume-backup | the one-archive-per-run file name (`backup-<timestamp>.tar.gz`), the "one directory per mounted thing" archive layout, the pruning-prefix rule (only our own names are eligible for rotation), the remote-backend list (S3 / WebDAV / SSH) as the future destination interface |
| nautical | the **count-based** rotation (`keep` archives, not days), the "stop before the backup" default, and the group semantics — a compose stack is one unit that stops and starts together |

Their retention models differ: docker-volume-backup rotates by age
(`BACKUP_RETENTION_DAYS`), nautical by count. Gen asked for "a certain number
of backups kept at a time", so we rotate by count and keep the age rule out.

### 9. Ownership: the worker creates the directories, the archive never dies on one

Two layers, and the guarantee they give.

**Layer 1 — the archive builder.** `build_archive` catches the `OSError` a
read can raise and records the path instead of propagating it; the walk gets
an `onerror` handler so an unreadable **directory** is recorded instead of
silently dropped. The manifest carries a `skipped` array (`path`, `source`,
`reason`); the run report carries the same list and an `complete` flag; the
UI shows them as a warning; the restore names them. The manifest holds
**every** skipped path; the report and the index record carry a count plus
the first 50. The node's archive index (`backups.yaml`) carries the gaps of
every archive it published **or stored** (an uploaded archive is indexed
with its gaps too), because the manifest is the archive's *last* member —
reading it decompresses the whole archive, and no page render should pay
that.

**Layer 2 — the provisioning.** `ComposeService.start()` pre-creates every
bind-mount source the **rendered** compose file declares, as the host user,
before `docker compose up` — the same directories Docker would have created,
created by the worker instead. The rule is *create what is missing, never
touch what exists*: an existing directory keeps its owner and mode, so the
`ensure_writable_dir` hook (which exists for the images that need a foreign
uid) still decides the mode. The `docker` kind already does this
(`dbd8a23`); the compose kind now does too.

**The guarantee.**

1. *No service directory is ever created by the Docker daemon.* Every
   bind-mount target the worker provisions is created by the worker, as the
   host user, before the container starts.
2. *The archive never aborts because of a file's ownership or mode.* An
   unreadable path is skipped, named in the manifest, named in the report and
   shown in the UI.
3. *An incomplete archive says so.* `complete: false`, the `skipped` list, and
   a restore that names the gaps before it replaces anything.
4. *What the mechanism does not do*: it does not read what the host user
   cannot read. The worker runs as the desktop user; it cannot chown what it
   does not own, and it does not escalate to root. A postgres cluster at
   `0700 postgres:postgres` and a `0600` file written by a root container stay
   outside the archive. The designed closure is the **helper container** (§7) —
   a root-side `tar` of the path, folded into the archive — which this ADR
   specifies and this task does not implement.

### 10. Rejected alternatives

- **Adopt docker-volume-backup as a managed companion container.** It gives
  tar + S3/WebDAV/SSH for free. Rejected: it duplicates the settings, the
  schedule and the credentials; its rotation is by age; it cannot restore;
  its mount set is fixed at container-create time and changes as the service
  set changes; and it would stop containers the worker has already stopped.
  It stays a documented escape hatch and a source of the archive conventions.
- **Adopt nautical.** Rejected for the reasons above, plus: rsync produces a
  directory tree, not a downloadable file; it has no remote destination; its
  layout convention does not fit the service-centric model; and its REST API
  is a second authenticated surface.
- **Per-service archives with a per-service quiesce window.** Rejected: N
  stop/start cycles instead of one, N archives instead of one file, and a
  restore that has to reassemble N pieces.
- **A per-service `data:` block in the declarative spec (round 1's design).**
  Rejected at the plan gate: the scope belongs in the settings the operator
  asked for, and a spec block would mean editing the shipped specs and
  re-declaring what the registry already knows. The cost is that a service
  cannot narrow its own scope to a subpath — a follow-up, not a blocker.
- **A scheduled backup in this ADR.** Rejected: the schedule is not part of
  the vision, and `POST /v1/backups` is the one request a systemd timer
  (or the orchestrator) would make later.
- **Fail the run when a path cannot be read.** Rejected: the run would die on
  a foreign-owned file that the operator cannot fix from the worker (the fix
  is a `sudo chown`), and the archive would be lost with it. Skipping and
  reporting keeps the rest of the node's data recoverable and tells the
  operator exactly what is missing.
- **Silently skip what cannot be read.** Rejected: that is what the first
  implementation did, and it produced a "successful" backup with no postgres
  cluster in it. A silent omission is a lie; the skip is recorded in the
  manifest, the report and the UI.
- **Run every container as the host user.** The mechanism — the `user:` line
  plus the `puid`/`pgid` options, the `romm` spec's pattern — is the right
  answer for an image that supports a non-root run, and it is a per-service
  change that needs a live smoke test per image. It is not a framework
  change: the worker cannot decide for an image whether its entrypoint
  survives a non-root uid. Documented as the per-service recipe; not applied
  here.

## Consequences

**Positive**

- The node's irreplaceable state becomes recoverable with one archive, one
  restore and one rotation rule, and the operator drives all of it from the
  surface they already use.
- The scope is derived, not declared: no shipped spec changes, and a service
  added tomorrow is covered by the next run without anyone editing a YAML.
- The model vault (226 GB) and the media vault are excluded by construction —
  they live outside the service directories — and can be added deliberately.
- The stop/start is the worker's own, so uv services are quiesced too, and the
  restart is batched so a node with twenty services does not stampede.
- The restore is reversible until it is confirmed good: the pre-restore copy
  survives a failed restart, and the report says where it is.
- The archive is one file, which makes "download it", "push it to a remote"
  and "schedule it" all trivial follow-ups.
- The node's data directories are created by the worker, as the host user, so
  the "some services' folders are owned by root" class of problem does not
  come back for a service provisioned from now on.
- A backup run no longer dies on a foreign-owned file: the archive is built,
  verified and published, and the report names what it could not read.

**Negative**

- Every backup stops every service. On a node with twenty services that is a
  visible outage; the archive has to be small and fast for that to be
  acceptable. The accepted limitation (no per-store consistency) is what
  makes the stop mandatory.
- The archive holds secrets (the admin token, the database password). The
  backup directory must be `0700` and the archives `0600`, and a downloaded
  archive is a credential.
- The node-level state files (`enabled_services.yaml`,
  `port_allocations.yaml`, `catalog.json`) are deliberately **not** archived:
  they are the worker's live bookkeeping, and restoring them would fight the
  live state. The restore leaves them alone and says so in the report.
- The scope cannot be narrowed per service below "the whole service
  directory". A service that keeps a large cache inside its data directory
  needs an exclude glob, not a declaration.
- The archive carries a per-file sha256 index, which costs one extra read
  pass over the payload and makes the archive bigger for many-small-file
  services.
- The worker's API grows seven endpoints and a new write surface (a
  departure from ADR-033, scoped and Tailscale-gated, in the spirit of
  ADR-038).
- The mechanism reports gaps it cannot close. A postgres cluster stays
  outside the archive until the helper-container path (§7) is implemented, or
  until the image is changed to run as the host user. The report says so on
  every run, which is the point.
- The preflight audit costs a stat/list of every scope entry — cheap, and it
  happens before the services are stopped.
- The compose kind's `start()` used to run `docker compose pull` on every
  start, so a stop-all / restart-all cycle re-checked the registry for
  every stack's images. The pull is now skipped when every rendered
  image is already present locally (`docker compose up -d` pulls what is
  missing), so the backup cycle no longer depends on the registry.

**Neutral**

- The rotation counts archives, not days. An archive is only as good as the
  last run; a daily schedule with a weekly rotation is a different policy and
  is a settings change, not a redesign.
- The vault opt-in is per invocation, so "back up the media vault too" is an
  ad-hoc action rather than a standing configuration.
- The named-volume path is specified but not implemented; it exists so the
  agent-sandbox task does not have to change the archive format.

## Plan

`docs/arch/plans/plan-050-node-backup-archive-and-restore.md` — the
execution reference for this ADR.
