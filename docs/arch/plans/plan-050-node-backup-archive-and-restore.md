# Plan 050: Node backup archive and restore

**Repo:** `genesis-agent-backend` (worktree `worktrees/t-6zg9rq-app-data-backup/genesis-agent-backend`,
branch `se/t-6zg9rq-app-data-backup`, from `origin/main` @ `4eee079`, synced forward to
`f4404f4` before the work started)
**Task:** `t-6zg9rq` — *node backup archive and restore, backend only*.
**ADR:** `docs/arch/adr-050-node-backup-archive-and-restore.md`
**Contract:** `docs/notes/node-backup-contract.md`
**Status:** implemented — the plan below is the execution reference for ADR-050.

This is round 3. Round 1 (`j-rc3i2v`) was rejected at the gate in its entirety: its
per-service `data:` block in the declarative spec, its per-store consistency
(`sqlite .backup`, `pg_dump`) and its toolkit `gen backup` CLI are all gone. The
round-1 ADR was deleted; this ADR and this plan replace it. The toolkit gets **no
changes** in this task — the round-1 CLI workstream was dropped with the CLI
retirement (t-6frelr), and the orchestrator's future consumer is a separate task
(toolkit ADR-022) that will read the frozen contract above.

Round 2 was implemented (commits `371a3b2`, `763dc64`) and **rejected at the PR
gate** on Gen's dev box: the run failed with

```
the archive could not be built: [Errno 13] Permission denied:
'…/immich/ml-cache/clip/…/trees/8552324565….json'
```

Round 3 modifies the round-2 code — nothing is thrown away. §7 below is the
round-3 work: the ownership investigation, the changes it drove, and the tests.

---

## 1. Goal

One archive per run, containing the node's service data, configuration and state;
every service stopped while it is built; the operator triggering it, inspecting
it, downloading it and restoring it from the worker's own Settings page, with the
same operations available over the worker's REST API so a cluster-wide backup can
be triggered from the orchestrator later.

The deliverable is the worker ADR plus the subsystem, with at minimum a hermetic
backup/restore round-trip test for a sqlite-backed service.

## 2. The nine decisions (Gen's gate, 2026-11-29)

All nine were accepted with the plan's recommendation:

| # | Decision | Accepted |
|---|---|---|
| 1 | Adopt docker-volume-backup as a managed companion container, or keep the worker-native archive? | worker-native |
| 2 | Add a schedule in this task, or defer it? | defer — the API is the hook |
| 3 | Scope: three roots per service (data + config + state), or the container-volume data only? | three roots |
| 4 | Which archive directory? | a new `backup_path` setting |
| 5 | How many archives to keep? | 7 |
| 6 | Restart batch size? | 2 |
| 7 | Per-service grace timeout for the stop? | 30 s |
| 8 | Should the compose `start()` skip `docker compose pull` when the images are present? | yes |
| 9 | Are the vaults opt-in per invocation, or a standing setting? | per invocation |

## 3. The design

### 3.1 The unit is one node archive

```
<backup_path>/backup-<YYYY-MM-DD>T<HH-MM-SS>.tar.gz
  manifest.json            # run metadata, the scope, the file index with sha256
  data/<slug>/…            # <data_dir>/<slug>/…
  config/<slug>/…          # <config_dir>/<slug>/…
  config/services/<name>.overrides.json
  state/<slug>/…           # <state_dir>/<slug>/…
  extras/<n>/…             # the opted-in extra paths and the vaults
```

One archive, not one per service: the quiesce window is node-wide, the rotation
counts archives, and the download is one file. The file name is
docker-volume-backup's; the internals mirror its "one directory per mounted
thing" layout.

The **node-level state files** (`enabled_services.yaml`, `port_allocations.yaml`,
`catalog.json`) are deliberately not archived — they are the worker's live
bookkeeping, and restoring them would fight the live state.

### 3.2 The scope is derived, not declared

Every enabled service's data, config and state roots, taken from the service
registry's layout. No shipped spec changes; a service added tomorrow is covered
by the next run without anyone editing a YAML. The settings narrow it:

| Setting | Store | Default |
|---|---|---|
| `backup.keep` | `GENESIS_BACKUP__KEEP` | 7 |
| `backup.restart_batch` | `GENESIS_BACKUP__RESTART_BATCH` | 2 |
| `backup.stop_timeout_s` | `GENESIS_BACKUP__STOP_TIMEOUT_S` | 30 |
| `backup.services.include` | sidecar `<config_dir>/backup.json` | every enabled service |
| `backup.services.exclude` | sidecar | empty |
| `backup.include_paths` | sidecar | empty |
| `backup.exclude_globs` | sidecar | `**/installs/**`, `**/cache/**`, `**/*.log` |
| `backup.include_vaults` | sidecar | `false` |
| `paths.backup_path` | `GENESIS_PATHS__BACKUP_PATH` | `<data_dir>/backups` |

The **scalars** ride the existing override layer unchanged (`user-overrides.env`
is the topmost env-file layer, ADR-034) — the Settings page's existing "Save
overrides" button covers them with no new machinery. The **lists** need a
structured store: the node-level JSON sidecar at `<config_dir>/backup.json`,
written atomically with mode 0600 and sorted keys, the same shape as the
per-service sidecar in `utils/config_overrides.py`.

The **vaults** are opt-in *per invocation* (a checkbox on the trigger, a body
field on the API), not a standing setting: they are huge (the model cache is
~226 GB) and the model cache is fleet-wide state, not this node's.

### 3.3 The flow

**Backup:** lock → resolve the scope → record the running services → stop them
(in reverse registration order, each with the grace period) → build the archive
into a temporary file → verify every file against its digest → rename it into
place → rotate → restart the services that were running, in batches of
`restart_batch`, waiting for each batch to report ready → write the report.

A service that refuses to stop aborts the run: the already-stopped services are
restarted and the report says why. A verification failure deletes the temporary
file, rotates nothing, and is reported.

**Restore:** lock → validate the archive (it must carry a `manifest.json`; the
host must match unless the mismatch is explicitly allowed) → extract beside the
archives → record the running services → stop them → swap the scope entries the
archive covers (the live path moves aside to
`<path>.restore-backup-<timestamp>`, the extracted path moves in) → **carry the
excluded paths over** (what the archive excluded — the installed binaries, the
cache, the logs — was never in it, so the live tree's copy is moved out of the
aside into the restored tree) → restart in batches → remove the aside copies.
On a failed restart the aside copies are **kept** and the report names them.

The restore never overwrites silently: the UI asks for an explicit confirmation
and the API requires `confirm=true`.

### 3.4 The state

```
<state_dir>/backups.yaml          # the archive index + the last run's report
<state_dir>/backups.lock          # the flock file (a sibling, not the registry)
<state_dir>/backups/jobs/<id>.json  # an in-flight job's state
<backup_path>/backup-*.tar.gz     # the archives
```

`backups.yaml` mirrors `port_allocations.yaml`: atomic write (`.tmp` +
`os.replace`), mode 0600, mutated under an exclusive `flock` on the **sibling**
lock file with a re-read inside the lock. The lock is a sibling because the
registry is written by atomic rename, which swaps the inode.

The **job state lives on disk**, not in memory: a run started through the API
must be visible to the UI process and the other way round — the on-disk state is
authoritative, the in-memory copy is a cache (the ADR-053 rule).

### 3.5 The surfaces

**UI** — a "Backup" section inside the Settings page (`genesis_worker/ui/_backup_panel.py`),
not a separate nav page: the status block, the live progress of an in-flight
job, the settings form, and the actions (Back up now behind a warning that names
the services that will be stopped, per-archive Download and Restore behind a
serious-warning confirmation, and Restore from a file).

**API** — the seven endpoints of `docs/notes/node-backup-contract.md`, job-based.
The write endpoints are a scoped departure from ADR-033's read-only posture, in
the same spirit as ADR-038's service-control endpoints, and they inherit the
same Tailscale-only network gate.

### 3.6 What was not built

- **No schedule.** Deferred: `POST /v1/backups` is the one request a systemd
  timer (or the orchestrator) would make later.
- **No off-node destination.** The archive is a single file, so "push it to a
  destination" is a one-file copy.
- **No named-volume capture.** Specified, not implemented: the future agent
  sandbox's volume is captured through a helper container whose stdout the
  worker folds into the archive. The archive format (`extras/<n>/`) and the
  scope model already accommodate it.
- **No size ceiling on a run.** The plan's risk list mentions aborting a run
  whose estimate exceeds a configurable ceiling; no such setting is in the
  settings table, so none was invented. The scope panel shows the estimate.

## 4. The files

| Area | Path | Change |
|---|---|---|
| ADR | `docs/arch/adr-050-node-backup-archive-and-restore.md` | new |
| Plan | `docs/arch/plans/plan-050-node-backup-archive-and-restore.md` | new (this file) |
| Contract | `docs/notes/node-backup-contract.md` | new — the frozen REST contract |
| Settings | `genesis_worker/settings.py` | `PathsSettings.backup_path` + `resolved_backup_path`; `Settings.backup: BackupSettings` |
| Store | `genesis_worker/utils/config_overrides.py` | `backup_settings_path` / `read_backup_settings` / `write_backup_settings` |
| State | `genesis_worker/utils/state/backups.py` | the `backups.yaml` index — atomic write, 0600, the flock discipline |
| Subsystem | `genesis_worker/utils/backups/__init__.py` | new package |
| Subsystem | `…/backups/settings.py` | the effective settings |
| Subsystem | `…/backups/scope.py` | the scope resolution |
| Subsystem | `…/backups/archive.py` | the tar builder, the manifest, the file index, the verification, the extraction |
| Subsystem | `…/backups/rotate.py` | the count-based rotation with the pruning-prefix rule |
| Subsystem | `…/backups/quiesce.py` | stop-all (reverse order, grace period) and the batched restart |
| Subsystem | `…/backups/runner.py` | `run_backup`, `run_restore` |
| Subsystem | `…/backups/job.py` | the background job: thread, cancel event, capped log, terminal states, on-disk job state |
| Facade | `genesis_worker/facade.py` | the backup methods and the settings read/write |
| API | `genesis_worker/api/routes/backups.py` | the new router |
| API | `genesis_worker/api/app.py` | register the router |
| API | `genesis_worker/api/schemas.py` | the request/response models |
| UI | `genesis_worker/ui/_backup_panel.py` | new — the Backup section |
| UI | `genesis_worker/ui/settings.py` | render the Backup section |
| View models | `genesis_worker/utils/models.py` | `BackupArchive`, `BackupReport`, `BackupJobView` |
| Lifecycle | `genesis_worker/utils/services/compose_service.py` | the `start()` skips the pull when every image is present (decision 8) |
| Docs | `README.md` | a short mention |
| Tests | `genesis_worker/tests/test_backup_*.py` | new — see §5 |
| Tests | `genesis_worker/tests/test_settings_ui.py`, `test_api.py` | extended |
| Tests | `genesis_worker/tests/test_compose_pull_skip.py` | new — decision 8 |

**No declarative spec changes.** `test_declarative_specs.py` stays green
untouched, and the shipped specs are unchanged.

## 5. The tests

| Test | What it proves |
|---|---|
| `test_backup_settings.py` | the effective settings: the sidecar + the `GENESIS_BACKUP__*` overrides; the scalar knobs round-trip through `user-overrides.env`; a corrupt sidecar fails loudly |
| `test_backup_scope.py` | the scope derivation: an enabled service yields its data / config / sidecar / state entries; a disabled service yields none; the built-in excludes; the extras and the vault opt-in; the node-level state files are never in the scope |
| `test_backup_archive.py` | the archive layout; the `manifest.json`; the file index; the exclusions apply; the round trip build → extract → identical tree; the verification catches a corrupted member; a symlink is archived as a symlink |
| `test_backup_rotate.py` | the count-based rotation keeps the newest N; a foreign file in the directory survives; `keep=1` |
| `test_backup_state.py` | the `backups.yaml` index: atomic write, 0600, the flock, a corrupt file reads as empty |
| `test_backup_quiesce.py` | stop-all stops the running services in reverse order with the grace period; a service that refuses to stop aborts the run; the restart is batched and waits between batches |
| `test_backup_restore.py` | **the hermetic backup/restore round trip for a sqlite-backed service**: back up → mutate → restore → the original rows are back; the swap moves the live dir aside and removes it on success; a failed restart **keeps** the aside copy and the report says where it is; the restore refuses without an explicit confirmation |
| `test_backup_job.py` | the job state machine: the thread, the cancel event, the capped log, the terminal states, the on-disk job state |
| `test_backup_api.py` | the endpoints: 202 + `job_id` on a run; 404 for an unknown archive; 409 when a run is already in flight; the restore refuses without `confirm`; the download returns the archive bytes with `application/gzip`; the upload accepts an archive |
| `test_backup_ui.py` | the Backup section renders: the status block, the settings, the warning panel before a backup, the serious-warning confirmation before a restore, the archive table |
| `test_backup_integration.py` | opt-in (`pytest -m integration`): a real container with a bind-mounted SQLite database, stopped for real, backed up, mutated and restored |
| `test_settings_ui.py` (extended) | the Settings page still renders with the new section; the backup knobs ride the override layer |
| `test_api.py` (extended) | the new router is registered; the read endpoints' shapes |
| `test_declarative_specs.py` (unchanged) | the shipped specs still load — the round-2 design adds no spec concept |

## 6. Deviations from the plan, and why

1. **The download path is `/v1/backups/archives/{name}/download`**, the plan's
   §3.3.6 spelling. The round-2 ADR had written `{name}`; the ADR was
   corrected to match the plan before the code landed.
2. **The archive's own sha256 lives in the index and the report, not in the
   manifest.** A file cannot contain its own digest; the manifest carries the
   *payload* digest (a digest over the per-file digests) and the archive's own
   digest is computed after the file is closed.
3. **A malformed sidecar raises `TypeError` where its *shape* is wrong** and
   `ValueError` where its *content* is wrong. The repo's lint rules (TRY004)
   require the distinction; both fail loudly.
4. **The compose `start()` skips the pull only when every rendered image is
   present locally** (decision 8). `docker compose up -d` pulls what is
   missing, so the explicit pull is redundant in that case.

## 6a. Fix round 1 — what the code review changed

| # | Finding | Fix |
|---|---|---|
| F1 | **required** — the restore silently deleted the content the archive excluded: the live `<data_dir>/<slug>` was swapped for the extracted tree, which has no `installs/`, and the aside was deleted on success — a uv service was left with no binary | the exclude globs are recorded in `manifest.json`; the restore **carries the excluded paths over** from the aside into the restored tree and names them in the report (`carried_paths`). The loss is no longer possible, and it is never silent |
| F2 | a corrupt `backup.json` took the whole Settings page (and the API endpoint) down | the panel's reads are guarded and the failure is shown inline; `GET /v1/backups` answers 500 with the reason in `detail` |
| F3 | clearing "Archive location" made the archives land in the process cwd (`""` → `Path(".")`) | the panel skips the key when the field is empty, and the override merge treats an empty value as "unset" for the optional paths |
| F4 | the upload path created the archive directory 0755 | `save_uploaded_archive` chmods it 0700, like the run path |
| F5 | "entries the archive does not cover are left alone and reported" was only logged | the entries are in the report (`uncovered`) and named in its message |
| F6 | cancellation was a no-op in practice | the cancel is checked between the phases (before the build, after the build, before the swap). The archive build itself is not interruptible |
| F7 | the index kept the records of rotated-away archives | the index is pruned against the on-disk set when a run is recorded |
| F8 | the busy path wrote the index without the lock | the rejected run does not write the index at all — the in-flight run owns it. The report says so |
| — | a vault-inclusive archive was unrestorable (the allowed roots did not include the vaults) | the restore's allowed roots include the vaults and the extra paths; the backup report names the extra paths it carried, and the UI warns that a vault-inclusive archive replaces the vaults' content too |
| — | the compose pull-skip comment still claimed the pull always ran | the comment was corrected (the behaviour is unchanged) |
| — | "six endpoints" in the ADR and this plan | seven — the download and the upload are endpoints of their own |
| — | the contract did not mention the upload's symlinks | the contract's threat section now says an uploaded archive is trusted to carry symlinks |

## 7. Open items

- The **size ceiling** on a run (the plan's risk list) is not implemented — no
  setting for it exists in the approved settings table.
- The **off-node destination** and the **schedule** are deferred by the gate.
- The **named-volume capture** is specified (ADR-050 §7) but not implemented; the
  agent-sandbox task will need it.
- The **orchestrator's cluster-wide trigger** is a separate task (toolkit
  ADR-022) that consumes `docs/notes/node-backup-contract.md`.

## 7. Round 3 — the ownership work

### 7.1 What the investigation found

**The Docker daemon creates the service directories, as root.** The compose
kind's `_ensure_volume_dirs()` walks `config.extra_volumes` — the spec's
top-level `volumes:` block. The shipped compose specs declare their mounts
*in the compose template*, so `extra_volumes` is empty and the method is a
no-op. `docker compose up` then creates every missing bind-mount source as
`root:root 0755` — the whole missing chain, not just the leaf. The **docker**
kind was fixed on 2026-09-16 (`dbd8a23`); the **compose** kind never was.

**Every shipped image runs as root** (`docker image inspect` → `User=[]` for
immich-server, immich-machine-learning, the immich postgres, valkey,
paperless-ngx and romm). Two consequences:

- a root-owned **file** the worker cannot read — the machine-learning
  container's HuggingFace cache is written through a temporary file, so its
  metadata lands at mode `0600` and the archive build died there;
- a root-owned **directory** the worker cannot even list — a postgres cluster
  is `0700` and owned by the image's `postgres` uid 999. `os.walk` swallows
  that error, so the directory vanished from the archive **silently**: the
  round-2 "successful" backup of that node held no database at all.

**The exclusion rules did not apply.** The matcher was `fnmatch`, where
`**/cache/**` cannot match a leading segment — the built-ins never applied to
a top-level `cache/`, `installs/` or `ml-cache/`. And the sidecar's
`exclude_globs` *replaced* the defaults, so one operator pattern silently
dropped all three.

### 7.2 The changes

| Area | Path | Change |
|---|---|---|
| Archive | `utils/backups/archive.py` | an unreadable file or directory is **skipped and recorded** (`SkippedPath`), never fatal; the walk gets an `onerror` handler; the manifest gains `skipped` + `complete` (`MANIFEST_SCHEMA_VERSION` → 2); the exclusion matcher becomes a **path glob** (`**/` = zero or more segments) and is one function (`path_glob_excluded`) used by the walk, the builder, the carry-over and the preflight |
| Settings | `utils/backups/settings.py` | `**/ml-cache/**` joins the built-ins; the sidecar's list is **added to** them, never a replacement |
| Preflight | `utils/backups/preflight.py` | **new** — `ScopeAudit`, `audit_scope()`: who owns each scope path, whether the worker can read and write it, and the `chown` line that fixes it |
| Runner | `utils/backups/runner.py` | the preflight step (before the services are stopped); the report's `skipped_paths` / `complete` / `archive_skipped_paths` / `preflight`; the restore names the archive's gaps and the paths it could not carry over |
| Report model | `utils/models.py` | `BackupReport.skipped_paths`, `.skipped_count`, `.complete`, `.archive_skipped_paths`, `.archive_skipped_count`, `.preflight` |
| State | `utils/state/backups.py` | the archive record carries the archive's gaps — the manifest is the archive's *last* member, and reading it decompresses the whole archive |
| Facade | `facade.py` | `backup_preflight()`; `backup_archive_gaps()`; the preflight in `start_backup()` and in `start_restore()`; an uploaded archive is indexed with its gaps, so the restore panel never reads its manifest |
| API | `api/schemas.py`, `api/routes/backups.py` | the `preflight` block on `GET /v1/backups` (a field, not an endpoint) |
| UI | `ui/_backup_panel.py` | the ownership table; the "incomplete" warning; the restore's gap list behind an explicit acknowledgement; the exclude box now says *added to* the built-ins |
| Service | `utils/services/compose_service.py` | **the provisioning fix** — the rendered compose file's bind-mount sources are pre-created as the host user, before `docker compose up` |
| Service | `utils/services/docker_service.py` | the same rule: create what is missing, never touch what exists |
| Docs | `docs/notes/node-backup-contract.md`, `README.md` | the new `preflight` block, the report's new fields, the ownership guarantee |

**No declarative spec changes.** `test_declarative_specs.py` stays green
untouched, and the shipped specs are unchanged.

### 7.3 The guarantee

1. *No service directory is ever created by the Docker daemon* — the worker
   creates every bind-mount target it provisions, as the host user.
2. *The archive never aborts because of a file's ownership or mode* — an
   unreadable path is skipped, named in the manifest, named in the report and
   shown in the UI.
3. *An incomplete archive says so* — `complete: false`, the `skipped` list, and
   a restore that names the gaps before it replaces anything.
4. *What it does not do*: it does not read what the host user cannot read.
   The worker runs as the desktop user; it cannot chown what it does not own
   and it does not escalate to root. A postgres cluster at `0700` stays
   outside the archive and is reported on every run. The designed closure is
   the helper container (ADR-050 §7) — specified, not implemented.

### 7.4 The tests

| Test | What it proves |
|---|---|
| `test_backup_archive.py` | an unreadable file is skipped and recorded (uid-independent: the `open` is stubbed); an unreadable directory is recorded, not dropped — twice over: the real `0000` permission and the uid-independent stub (`scandir` raises); the path glob matches a top-level directory; an excluded directory is never read at all |
| `test_backup_preflight.py` | the audit names the owner, the mode and the `chown` line; a readable path audits clean; an excluded path is not audited |
| `test_backup_runner.py` | a run over an unreadable file completes: `ok`, `complete: false`, the gaps listed, the services restarted; the report and the index record carry a count plus the first 50 paths, the manifest the full list |
| `test_backup_restore.py` | the restore names the gaps the archive records; a live path the worker cannot read is still swapped, and the excluded paths that could not be carried over and the copy that could not be removed are both reported — the carry-over loss is gated uid-independently (the `scandir` stub) |
| `test_backup_settings.py` / `test_backup_scope.py` | the built-ins always apply; the sidecar's list is additive; `**/ml-cache/**` is in the defaults |
| `test_compose_bind_mount_dirs.py` | the bind-mount targets exist before `docker compose up`, as the host user; an existing directory keeps its owner and mode; a named volume, a relative source and a `${…}` source are skipped; nothing outside the declared mounts is touched |
| `test_compose_install_flow.py` | the install flow still works with the pre-creation in place |
| `test_declarative_specs.py` (**unchanged**) | the twenty shipped specs still load — round 3 changes no spec |

### 7.5 Deferred on purpose

- **The helper-container capture** of the postgres clusters (ADR-050 §7): it
  runs a container as root, it needs an image with `tar` on the node, and it
  makes the archive builder stream. The data at risk is the *index*
  (rebuildable); the irreplaceable data is already covered. The gap is
  reported on every run.
- **The per-image `user:` recipe** (`user: "$options.puid:$options.pgid"`,
  the romm pattern): it needs a live smoke test per image, and the failure
  mode is a broken service. It is a per-service follow-up, not a framework
  change.
