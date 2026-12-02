# Plan 056: Cluster dashboard service — the worker-side declarative spec

**Repo:** `genesis-agent-backend` (worktree
`worktrees/t-xypn8m-cluster-dashboard/genesis-agent-backend`, branch
`se/t-xypn8m-cluster-dashboard`, from `origin/main` @ `f4404f4`, merged
with `origin/main` @ `763bc95` on 2026-12-02)
**Task:** `t-xypn8m` — *add a cluster-wide dashboard service to the genesis
infrastructure toolkit*
**Orchestrator-side decision:**
`genesis-infrastructure-toolkit/docs/arch/adr-026-cluster-dashboard-service.md`
(Status: Accepted) + its plan
`genesis-infrastructure-toolkit/docs/arch/plans/plan-026-cluster-dashboard-service.md`
**Status:** implemented — this file records what landed.

---

## 1. Goal

The operator should not have to remember the URL of every service in the
cluster. The **orchestrator** owns the configuration (the base domain, the
hostname overrides, the live fleet state); the **worker** owns the deployment
of the dashboard service itself.

This repo's half is the deployment side: one declarative service spec that
registers a `dashboard` service in the worker's catalog, so that
`POST /v1/services/dashboard/install` + `/start` works. Until this spec
exists, the orchestrator's deploy answers **404** ("service not registered on
worker") — so the two halves land together.

## 2. Why no ADR here

The backend's `AGENTS.md` reserves ADRs for architectural decisions —
"changes that cross the framework/plugin boundary, change a contract,
introduce a new pattern, or have multiple valid alternatives with meaningful
tradeoffs". A declarative service spec is **routine implementation inside the
established pattern**: the backend's own "Adding a new service: declarative
YAML first" section prescribes exactly one YAML file and no ADR, and none of
the shipped declarative specs has an ADR of its own (the two closest
analogues — `prometheus.yaml` and `traefik.yaml` — are orchestrator-configured
services too, and neither has one).

The cross-repo contract is already owned by the toolkit's ADR-026. This
repo's record is therefore **this plan** plus a section in
`docs/notes/orchestrator-service-control.md`.

## 3. The tag verification (done before the spec was written)

The image's config path, required environment, internal port and tile schema
are the contract the orchestrator's renderer codes against, so they are
verified **first** and recorded in the spec's header. Verified 2026-11-30
against the pinned tag `v2.8.0` of `ghcr.io/gethomepage/homepage`:

| Fact | Value | Where it comes from |
|---|---|---|
| image | `ghcr.io/gethomepage/homepage:v2.8.0` | the repo's latest release (2026-11-11); the tag exists in the registry (manifest fetch → HTTP 200) |
| config dir | `/app/config` | `CONF_DIR = process.env.HOMEPAGE_CONFIG_DIR \|\| join(process.cwd(), "config")`; `WORKDIR /app`. The entrypoint only symlinks `/config → /app/config` when `/app/config` is **absent**, so a bind mount there wins |
| config file | `services.yaml` | `checkAndCopyConfig("services.yaml")` — the file name is fixed. A missing file makes the image `process.exit(1)` (the skeleton is not in the runtime image), so the file must exist before the container boots |
| tile schema | a top-level **array** of groups; each group a single-key mapping to a list of tiles; each tile a single-key mapping to `{href, description, …}` | `docs/configs/services.md` (v2.8.0) |
| required env | `HOMEPAGE_ALLOWED_HOSTS` | `src/utils/auth.js` — without it the image answers **400** to a `Host` header that is not allow-listed. `*` allows every host (`if (process.env.HOMEPAGE_ALLOWED_HOSTS === "*") return true;`) |
| internal port | `3000` | the image's Dockerfile: `ENV PORT=3000`, `EXPOSE $PORT` |
| health path | `/api/healthcheck` | the image's own `HEALTHCHECK` target |

Two corrections against the sketch the plan carried:

- **`HOMEPAGE_FILE` does not exist.** The image has no env var for the
  config file's name — `services.yaml` is fixed. The spec does not declare it.
- **The tile schema is a nested mapping, not a flat record.** The plan's
  provisional `{"Name": …, "Link": …, "Description": …}` tiles are replaced
  by the image's own shape (the tile's name is the mapping key, the link is
  `href`, the subtitle is `description`). The body key stays `services`.

## 4. The file-by-file record

| # | File | Change |
|---|---|---|
| 1 | `genesis_worker/services/_declarative/dashboard.yaml` | **new** — the declarative service spec: the image + pinned tag, the `ports:` block (host `$options.listen_port` → container `3000`), the config-dir mount at `/app/config`, the `HOMEPAGE_ALLOWED_HOSTS=*` env, and the `materialize_orchestrator_config` hook (`key: services`, `target: $config_dir/services.yaml`, `format: yaml`) |
| 2 | `genesis_worker/tests/test_declarative_specs.py` | `"dashboard.yaml"` added to `_BUILT_IN_SPECS` (the hard-coded tuple — a spec outside it is **not** covered by the parametrized gates); a dashboard-specific section (identity + canonical name, the pinned image + the published port, the config-dir mount + the hook's key/target/format); `test_service_registry_discovers_declarative_specs` now resolves `registry.get("dashboard")` |
| 3 | `docs/notes/orchestrator-service-control.md` | a new section, "Example: dashboard start body": the body's one key (`services`), the tile list's shape, the hook's target, and the loud-failure rule (ADR-038) |

No registry edit, no `__init__.py` change: `registries.py::_declarative_spec_paths`
walks `services/_declarative/*.yaml`, so the service appears in the worker's
catalog (and in the Service Catalog page and the per-node dashboard) on its
own.

## 5. The contract the orchestrator codes against

| Fact | Value |
|---|---|
| worker-side service name | `dashboard` |
| canonical label | `dashboard` (ADR-051) — the route is `dashboard.<domain>` while exactly one live instance exists |
| published port | host `8093` (an option, `$options.listen_port`), container `3000` |
| config body key | `services` |
| config file | `<config_dir>/services.yaml` (YAML) |
| body shape | the image's own group/tile list (see §3) |

A body without the `services` key makes the start fail loudly: the hook
raises `ValueError` and the container never starts, so a stale on-disk file
is never served by accident.

## 6. QA gate

The backend's four gate commands (its `AGENTS.md`: "Verify with these four.
All must pass."):

```bash
cd /home/gentran/Documents/worktrees/t-xypn8m-cluster-dashboard/genesis-agent-backend
uv run ruff check --fix genesis_worker
uv run ruff format genesis_worker
uv run pytest -q
uv run pyright
uv run ruff check genesis_worker
uv run ruff format --check genesis_worker
```

## 7. Cross-references

- `genesis-infrastructure-toolkit/docs/arch/adr-026-cluster-dashboard-service.md`
  — the orchestrator-side decision (the plugin, the page, the route view as
  the config source, the route-publication step). Renumbered from ADR-025 on
  2026-12-02, when the traefik task (t-2z2wtc) landed its own toolkit
  ADR-025 on `origin/master`.
- `genesis-infrastructure-toolkit/docs/arch/plans/plan-026-cluster-dashboard-service.md`
  — the orchestrator-side file-by-file plan.
- ADR-035 — the declarative service template (the pattern this spec follows).
- ADR-038 — orchestrator service control (`materialize_orchestrator_config`).
- ADR-051 — declared service ports and canonical names (the `ports:` block
  and the `canonical_name`).
- `docs/notes/orchestrator-service-control.md` — the cross-repo contract note.
