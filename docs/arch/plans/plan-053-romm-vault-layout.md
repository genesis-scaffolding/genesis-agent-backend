# Plan 053: ROMM vault layout — config ownership, roms collection, assets and resources

**Repo:** `genesis-agent-backend` (worktree `worktrees/t-lmhs02-romm-spec/genesis-agent-backend`,
branch `se/t-lmhs02-romm-spec`, from `origin/main`)
**Task:** `t-lmhs02` — *ROMM spec: config dir root-owned on fresh instances; roms mount should be
media_vault/romm/roms -> /romm/library/roms; missing assets and resources mounts*
**ADR:** none — the change is confined to the declarative spec (ADR-053 governs the compose kind's
identity and env file, not the library layout).
**Status:** implemented.

---

## 1. Goal

Four defects in the ROMM declarative service
(`genesis_worker/services/_declarative/romm.yaml`, `kind: compose`):

1. **The config directory is root-owned on a fresh instance** — the directory mounted at
   `/romm/config` is created by Docker as root, so the non-root app container cannot write it.
2. **The ROMs directory naming and the mount target are wrong** — the ROMs collection belongs
   under a `romm` directory in the media vault (`<media vault>/romm/roms`), and it mounts at
   `/romm/library/roms` (the collection inside the library), not at the library root.
3. **The assets have no persistent mount** — save states die with the container.
4. **The resources have no persistent mount** — the scrapped artwork dies with the container.

Everything is expressible in the spec: no framework change, no new hook kind.

## 2. What the investigation found

- `ComposeService.start()` runs the pre-start hooks **before** `docker compose up`, so a hook
  can create a bind-mount target as the host user before Docker ever sees it.
- `ComposeService._ensure_volume_dirs()` walks `config.extra_volumes`, which is **empty** for a
  compose spec (the mounts live in the template) — so the framework's volume pre-creation never
  runs for ROMM, and Docker would create a missing source as root. The `ensure_writable_dir`
  hook is the only pre-creation mechanism a compose spec has.
- `ensure_writable_dir` creates the directory as the worker user, chowns it to the declared
  uid/gid, and resets the mode to 0755 after a successful chown. The `$options.puid` /
  `$options.pgid` values stay **ints** through the loader, so the chown branch is taken.
- The upstream image has no `USER` directive → the container runs as root unless the template
  says otherwise; the spec already declares `user: "$options.puid:$options.pgid"` and a
  `ensure_writable_dir` hook on `$state_dir/config` (ADR-053 / PR #24). Defect 1 was therefore
  already fixed upstream — what was missing was a regression test that locks the invariant.
- ROMM's database stores **library-relative** paths (`roms.fs_path = 'roms/gba'`), so the
  library root stays `/romm/library` and the collection directory under it is `roms`. The target
  layout `<media vault>/romm/roms -> /romm/library/roms` reproduces `/romm/library/roms/gba/…`
  exactly — the existing rows stay valid.

## 3. Design

1. Keep the app container's `user:` directive and the `ensure_writable_dir` hook on
   `$state_dir/config`; lock the invariant with a test that asserts every bind-mount target
   exists — and is not root-owned — when compose comes up.
2. `roms_dir` defaults to `$media_vault_path/romm/roms` and mounts at `/romm/library/roms`.
3. `assets_dir` (default `$media_vault_path/romm/assets`) mounts at `/romm/assets`.
4. `resources_dir` (default `$media_vault_path/romm/resources`) mounts at `/romm/resources`.

Each of the three vault directories gets its own `ensure_writable_dir` hook, so Docker never
creates them as root and the container user can write them.

## 4. File-by-file

| File | Change |
|---|---|
| `genesis_worker/services/_declarative/romm.yaml` | the three storage options, the three vault mounts, the two new `ensure_writable_dir` hooks, the storage-model comment block, the header's remediation command. |
| `genesis_worker/tests/test_declarative_specs.py` | the ROMM assertions for the new layout; the new storage-option, mount and pre-`up` regression tests. |
| `docs/tutorials/declarative-compose-services.md` | the worked ROMM example, the storage-model note, the option snippets and the bootstrap-test snippet. |
| `docs/docker-compose-support.md` | the ROMM design-doc snippet (volumes + the `roms_dir` default). |
| `docs/arch/plans/plan-053-romm-vault-layout.md` (new) | this plan. |

Not touched: the framework (`genesis_worker/utils/services/*`), ADR-053 (identity + env file, not
the layout), ADR-037 (the media vault root is unchanged).

## 5. Tests

| Test | Covers |
|---|---|
| `test_romm_compose_template_resolves_placeholders` | the new mount target; the old `roms:/romm/library` pairing is gone. |
| `test_romm_render_includes_options_and_dirs` | the three vault mounts in the rendered compose file. |
| `test_romm_declares_writable_dir_hooks_for_library_and_config` | one `ensure_writable_dir` hook per bind-mount target, with the resolved int uid/gid. |
| `test_romm_storage_options_default_under_the_romm_vault_dir` | the three storage options resolve under `<media vault>/romm`, are `type: path` and sit in the `Storage` group. |
| `test_romm_mounts_the_vault_roms_assets_and_resources` | the three vault mounts; the library root is not mapped. |
| `test_romm_creates_its_bind_mount_targets_before_compose_up` | every bind-mount target exists and is not root-owned when `docker compose up` runs. |

## 6. QA gate

```bash
uv run pytest -q
uv run pyright
uv run ruff check genesis_worker
uv run ruff format --check genesis_worker
```

## 7. Rollout

The spec is not the whole story: the host's vault and the files ROMM already created as root
stay where they are. One-time remediation on the host:

```sh
mkdir -p ~/media/romm
mv ~/media/roms ~/media/romm/roms          # -> ~/media/romm/roms/gba/*.7z
sudo chown -R "$(id -u):$(id -g)" ~/media/romm ~/.local/state/genesis-worker/romm
```

A persisted `ROMS_DIR` override in `<config_dir>/user-overrides.env` shadows the new default —
delete the line before starting the stack. ROMM is not in the worker's enabled set today, so it
has to be enabled before the backend reports it as running.
