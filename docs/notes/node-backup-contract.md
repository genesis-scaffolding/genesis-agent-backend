# Node backup and restore — worker FastAPI contract

**Status:** frozen. This document is the contract a future orchestrator
consumes to drive a cluster-wide backup; it mirrors the worker's
implementation one-for-one. The design it comes from is
[`docs/arch/adr-050-node-backup-archive-and-restore.md`](../arch/adr-050-node-backup-archive-and-restore.md).

## Context

The Genesis worker runs data-bearing services declaratively — `vaultwarden`
(all passwords, in a SQLite database), `paperless-ngx` (documents + OCR
index) — and owns the node's service data, configuration and state in
three directories per service:

| Root | Holds |
|---|---|
| `<data_dir>/<slug>` | the service's data — the bind-mount targets |
| `<config_dir>/<slug>` | the service's config directory |
| `<state_dir>/<slug>` | the service's state — the admin token, the signing key, the rendered compose file |

There was no mechanism to back any of it up and no way to restore it.
ADR-050 adds one: **one archive per run**, built while every service is
stopped, rotated by count, and restorable — from the worker's Settings
page or over this API.

A backup run stops every running service, builds the archive, and
restarts the services in batches. That takes minutes, so **every write
endpoint is job-based**: the caller gets a `job_id` and polls the job
endpoint.

## Auth

**v1: no application-level auth.** Tailscale is the network gate, the
same as the existing endpoints (ADR-033) and the same as ADR-038's
service-control endpoints. Bearer-token auth, when it lands, applies
uniformly to read and write endpoints.

The archives hold secrets (the vaultwarden admin token, the paperless
database password). A downloaded archive is a credential.

## Endpoints

### `GET /v1/backups`

The whole status in one call.

- **Response 200**:
  ```json
  {
    "settings": {
      "keep": 7,
      "restart_batch": 2,
      "stop_timeout_s": 30,
      "services": {"include": [], "exclude": []},
      "include_paths": [],
      "exclude_globs": [
        "**/installs/**",
        "**/cache/**",
        "**/*.log",
        "**/ml-cache/**"
      ],
      "include_vaults": false
    },
    "archives": [
      {
        "name": "backup-2026-11-23T14-30-00.tar.gz",
        "size_bytes": 1048576,
        "created_at": "2026-11-23T14:30:00+00:00",
        "sha256": "…",
        "verified": true
      }
    ],
    "last_report": {"kind": "backup", "ok": true, "message": "…"},
    "job": null,
    "preflight": [
      {
        "archive_path": "data/immich",
        "source": "/home/gentran/.local/share/genesis-worker/immich",
        "exists": true,
        "owner_uid": 0,
        "owner_name": "root",
        "mode": "0755",
        "readable": true,
        "writable": false,
        "reason": "owned by root (0755) — the worker cannot write in it",
        "remediation": "sudo chown -R \"$(id -u):$(id -g)\" /home/gentran/…/immich"
      }
    ]
  }
  ```

- `settings` is the **effective** configuration: the env / override
  layer's scalars plus the node-level JSON sidecar's lists. The
  `exclude_globs` list is the **built-ins plus** the operator's own
  patterns — the built-ins are always applied.
- `archives` is every stored archive, newest first.
- `last_report` is the previous run's report, or `null` when no run has
  happened yet.
- `job` is the **in-flight** job, or `null`. A job left `running` by a
  crashed worker process is not reported as in flight.
- `preflight` is the **ownership audit** of the scope: one entry per
  scope path and per immediate subdirectory, with the owner, the mode,
  whether the worker can read and write it, the reason when it cannot
  and the `chown` line that fixes it. An empty `reason` means the path
  is the worker's to read and write.

### `GET /v1/backups/archives`

The archive list, without the rest of the status.

- **Response 200** — an array of the archive objects above.

### `GET /v1/backups/archives/{name}/download`

Serve the archive's bytes.

- **Path param** `{name}` — the archive's file name.
- **Response 200** — the archive bytes, `Content-Type: application/gzip`.
- **Response 4xx**:
  - `404` — no archive with that name (a name that escapes the backup
    directory is refused the same way).

### `POST /v1/backups`

Start a backup run.

- **Request body** (optional):
  ```json
  {"include_vaults": true}
  ```
  - Omitted or `null` — use the standing setting.
  - `true` — this one run also archives the model vault and the media
    vault. They are huge (the model cache is ~226 GB) and the model
    cache is fleet-wide state, so the opt-in is per invocation.
- **Response 202** — `{"job_id": "<hex>"}`.
- **Response 4xx**:
  - `409` — a run is already in flight on this node. The caller should
    wait for it to finish and then retry.

**Behavior**

- The worker resolves the scope (every enabled service's data, config
  and state roots, narrowed by the settings), stops every **running**
  service (a service the operator had deliberately stopped stays
  stopped), builds the archive, verifies every file against its digest,
  renames the archive into place, rotates the old ones, and restarts the
  services in batches of `restart_batch`.
- **A path the worker cannot read never fails the run.** It is skipped,
  recorded in the archive's manifest (`skipped`) and named in the
  report's `skipped_paths` — the archive is published and the report
  says it is incomplete (`complete: false`). The operator cannot fix a
  foreign-owned file from the worker; the fix is a `sudo chown`, and
  the `preflight` block of `GET /v1/backups` names the paths that need
  it. The report carries a count plus the first 50 paths; the manifest
  holds the full list.
- The run is reported through `GET /v1/backups/jobs/{job_id}`.

### `POST /v1/backups/restore`

Restore a stored archive.

- **Request body**:
  ```json
  {"archive": "backup-2026-11-23T14-30-00.tar.gz", "confirm": true, "allow_host_mismatch": false}
  ```
  - `confirm` **must** be `true`. A restore replaces live data and never
    happens silently.
  - `allow_host_mismatch` lifts the check that the archive was taken on
    this node. It is `false` by default: an archive from another node is
    refused, because its recorded paths belong to that node's layout.
- **Response 202** — `{"job_id": "<hex>"}`.
- **Response 4xx**:
  - `404` — no archive with that name.
  - `409` — the confirmation is missing, or a run is already in flight.

**Behavior**

- The worker validates the archive (it must carry a backup
  `manifest.json`), refuses an archive taken on another host unless the
  host mismatch is explicitly allowed, extracts it beside the archives,
  stops the running services, and swaps the scope entries the archive
  covers: the live path moves aside to
  `<path>.restore-backup-<timestamp>` and the extracted path moves in.
- **The paths the archive excluded are carried over.** What the archive
  did not hold — the installed binaries (`**/installs/**`), the cache,
  the logs — was never in it, so the live tree's copy is moved out of
  the aside into the restored tree. A restore therefore never leaves a
  service without its binary. The carried paths are named in the
  report's `carried_paths`.
- **An archive that recorded skipped paths is restored with the gaps
  named.** The report's `archive_skipped_paths` lists them and the
  message repeats them; the UI's confirmation lists them and asks for
  an explicit acknowledgement (the API's `confirm=true` is that
  acknowledgement).
- The pre-restore copies are removed when the services come back up. If
  a restart fails — or if the worker cannot remove them (a
  root-owned directory) — they are **kept** and the report names them
  (`kept_copies`). A restore that breaks the node must not also destroy
  the state it was restoring over.
- Entries the archive does not cover are left alone and reported (the
  report's `uncovered`).

### `POST /v1/backups/restore/upload`

Restore an uploaded archive.

- **Query param** `confirm` — must be `true`, same rule as the stored
  restore.
- **Body** — `multipart/form-data` with a `file` field holding the
  archive.
- **Response 202** — `{"job_id": "<hex>"}`.
- **Response 4xx**:
  - `400` — the upload is empty.
  - `404` — the upload could not be stored.
  - `409` — the confirmation is missing, or a run is already in flight.

**Behavior**

- The upload is written into the backup directory (mode `0600`) and
  restored from there, so it takes exactly the same path as a stored
  archive.

### `GET /v1/backups/jobs/{job_id}`

One job's state, progress log and report.

- **Path param** `{job_id}` — the id a start endpoint returned.
- **Response 200**:
  ```json
  {
    "id": "…",
    "kind": "backup",
    "state": "running",
    "phase": "building backup-2026-11-23T14-30-00.tar.gz",
    "created_at": "2026-11-23T14:30:00+00:00",
    "updated_at": "2026-11-23T14:31:12+00:00",
    "log": ["scope: 3 entries", "stopping 2 service(s)", "…"],
    "report": null
  }
  ```
  - `state` is `running`, `complete`, `failed` or `cancelled`.
  - `report` is the run's report, or `null` while the run is still
    going. It carries `kind`, `ok`, `started_at`, `finished_at`,
    `message`, `archive_name`, `archive_path`, `size_bytes`,
    `file_count`, `verified`, `stopped_services`, `restarted_services`,
    `failures`, `kept_copies`, `carried_paths`, `uncovered`,
    `skipped_paths`, `skipped_count`, `archive_skipped_paths`,
    `archive_skipped_count`, `complete` and `preflight`.
  - `skipped_paths` are the paths that are not in the archive — the
    build's skips plus what the preflight knew would not be readable.
    In a **restore** report they are the excluded paths that could not
    be carried over from the pre-restore copy.
    `archive_skipped_paths` are the gaps the archive itself records.
    `complete` is `false` when there is a gap.
  - The two path lists carry **the first 50** paths; the matching
    `*_count` is the total. The archive's manifest holds the full
    list — the report is a report, not a listing.
- **Response 4xx**:
  - `404` — no job with that id.

## Threat model

The API is behind the same network gate as the rest of the worker's
surface (ADR-033): no application-level auth, Tailscale is the gate.

- **The archives hold secrets** — the vaultwarden admin token, the
  paperless database password. The backup directory is `0700`, every
  archive is `0600`, and a downloaded archive is a credential.
- **An uploaded archive is trusted to carry symlinks.** The extraction
  validates every member path (nothing may escape the scratch
  directory), but a crafted upload can plant a symlink inside the live
  tree. Within the Tailscale-only threat model this is accepted — the
  same person who can upload an archive can already write the worker's
  state — but it is worth knowing before the endpoint is exposed
  further.
- **A restore replaces live data.** It requires an explicit
  `confirm=true`, and the pre-restore copies survive a failed restart.

## Error body shape

All error responses use FastAPI's default `{"detail": "..."}` body.

## What the orchestrator does NOT need

- No bulk endpoint. The orchestrator issues one POST per node.
- No push. The archive is one file, so "push it to a destination" is a
  one-file copy (`rclone copy`, an S3 `PUT`, an `scp`). The off-node
  destination is not in this contract — the destination's security
  posture is the operator's to decide.
- No schedule. `POST /v1/backups` is the single request a systemd timer
  (or the orchestrator) would make.

## Validation expectations

- `{name}` must match a stored archive. Unknown names → 404.
- `confirm` must be `true` on both restore endpoints → 409 otherwise.
- Only one run may be in flight per node → 409 on the second request.
- The archive's recorded source paths must sit under the worker's data,
  config or state directory. A path outside them is refused and
  reported.

## Testing expectations

- Each endpoint should have at least: happy path, the documented 4xx.
- The backup and restore *runs* are covered by hermetic tests
  (`genesis_worker/tests/test_backup_*.py`); the endpoints' tests use
  the real facade with the services' lifecycle stubbed out.

## Out of scope for this contract

- Auth / authorization.
- Multi-orchestrator coordination.
- The off-node destination and the schedule.
- Cancellation of an in-flight run.
