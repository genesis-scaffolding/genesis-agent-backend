# Plan 061: ROMM bios mount — the library root is not host-writable

**Repo:** `genesis-agent-backend`
**Task:** hot fix — firmware/BIOS uploads 500 on the live node because
`/romm/library` is root-owned.
**Status:** implemented.

---

## 1. Goal

Firmware/BIOS uploads fail with a 500 (`PermissionError: [Errno 13]
Permission denied: '/romm/library/bios'`) on any instance deployed from the
current spec, while ROM uploads work. Give the bios collection the same
host-owned bind mount the roms collection already has.

## 2. What the investigation found

- The upstream image declares `VOLUME /romm`, so every `docker compose up`
  backs `/romm` with an **anonymous volume whose root is root-owned**
  (Docker creates volume roots as root; the image has no USER directive to
  change that).
- `/romm/library` is a plain directory inside that volume. The spec mounts
  only three vault directories (`roms`, `assets`, `resources`) and pre-creates
  their targets with `ensure_writable_dir` hooks — but the library **root**
  is not a mount target, so nothing creates or chowns it.
- The app container runs as uid 1000 (spec's `user:` directive). It can write
  into the roms bind mount (host-owned, chowned to 1000) but cannot create
  `bios/` inside the root-owned `/romm/library`. ROMM's firmware handler
  writes to `/romm/library/bios/<platform>` (default firmware structure
  `bios/{platform}`), so the first firmware upload of a platform fails at
  the mkdir with EACCES.
- Plan 053 fixed the three subdirectory targets and missed this: it never
  covered the library root or the bios collection.

## 3. Design

Add a fourth vault mount, same pattern as the other three:

1. New option `bios_dir` (`type: path`, default
   `$media_vault_path/romm/bios`, Storage group).
2. New `ensure_writable_dir` pre-start hook on `$options.bios_dir`, so the
   worker creates it as the host user and chowns it to the container uid
   before `docker compose up` — Docker never sees a missing target.
3. Template mount `$options.bios_dir:/romm/library/bios`.

The library root itself stays a directory inside the anonymous volume. That
is acceptable because ROMM writes every library collection under a mapped
path: roms at `/romm/library/roms`, bios at `/romm/library/bios`. The root
only needs to exist (it does — the app creates it at startup) and the
collections under it are host-owned.

## 4. File-by-file

| File | Change |
|---|---|
| `genesis_worker/services/_declarative/romm.yaml` | the `bios_dir` option, the hook, the template mount, the storage-model comment block. |
| `genesis_worker/tests/test_declarative_specs.py` | the bios mount in the placeholder, render, hook-set, storage-option, vault-mount and pre-up regression tests. |
| `docs/tutorials/declarative-compose-services.md` | the worked ROMM example: hook, mount, option. |
| `docs/docker-compose-support.md` | the ROMM structure snippet: mount + option. |
| `docs/arch/plans/plan-061-romm-bios-mount.md` (new) | this plan. |

## 5. Tests

`uv run pytest -q genesis_worker/tests/test_declarative_specs.py -k romm` —
19 passed. The full suite has 3 pre-existing failures unrelated to this
change (the ntfy base-domain tests, failing on `main` before and after).

## 6. Rollout

After the worker picks up the new spec and the stack is redeployed, the
host directory `~/media/romm/bios` is created by the hook. No data
migration: the firmware table is empty on the live node (every upload
attempt failed before writing). The anonymous volumes from previous
deploys can be pruned once the new stack is verified.
