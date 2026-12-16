# Adding a multi-container (docker compose) service declaratively

When the service you want to ship is **more than one container** — an app plus
its database, a proxy in front of a worker — the declarative path still
applies, but with `kind: compose` instead of `kind: docker`. You write one YAML
file under `services/_declarative/`, declare every image the stack uses, and
write the `docker-compose.yml` body once as a plain string. No Python plugin.

The single-container tutorial is
[`declarative-services.md`](declarative-services.md) — the options block, the
`$variable` substitution engine, the port conventions, and the test gates
described there all apply here unchanged. This tutorial covers only what is
different: the `images:` block, the compose template, and the two-phase
placeholder resolution that compose introduces.

## When to use `kind: compose`

- The upstream project ships (or effectively requires) a
  `docker-compose.yml` — app + database, app + queue, etc.
- You need `depends_on`, service-internal networking, or multiple healthchecks.

If the service is one container with env vars and bind mounts, use
`kind: docker` — it's simpler and the loader does more of the work for you.

## Anatomy of a compose spec

```yaml
version: 1
kind: compose                       # <- the only structural difference
name: romm                          # must equal the filename without .yaml
display_name: ROMM
description: Self-hosted ROM library manager
category: media

capabilities:
  has_web_ui: true
  can_install: true
  # ... other capability flags ...

resource_estimate:
  vram_bytes_typical: 0
  vram_bytes_min: 0
  cpu_cores_recommended: 2

# --- compose-specific fields -------------------------------------------

# The cluster-wide label this service answers to (optional).
canonical_name: romm

# The routable ports (optional). For the compose kind the template
# publishes the ports and this block declares them. The ROMM spec
# further down declares neither a label nor a block -- it uses the
# single-port form.
ports:
  - label: ui
    primary: true
    host: $options.listen_port
    container: 8080

# Every image the stack uses. If it's in the template, it's declared here.
images:
  - name: romm
    repo: rommapp/romm
    default_tag: latest
  - name: romm-db
    repo: postgres
    default_tag: 16-alpine

health_probe_path: /

# The compose file body as a plain string. See "The template" below.
compose_template: |
  version: "3.8"
  services:
    romm:
      image: $images.romm
      ...

# User-tweakable options — identical mechanics to kind: docker.
options:
  listen_host:
    type: string
    default: "0.0.0.0"
    ui_label: Listen host
    ui_group: Network
  listen_port:
    type: port
    default: 8101
    ui_label: Web UI port
    ui_group: Network
  roms_dir:
    type: path
    default: "$media_vault_path/romm/roms"
    ui_label: ROMs directory
    ui_group: Storage
  bios_dir:
    type: path
    default: "$media_vault_path/romm/bios"
    ui_label: BIOS directory
    ui_group: Storage
```

### The `images:` block

Image identity is **framework-level, not a user option**. Every image the
stack uses gets a `ComposeImage` entry:

- `name` — the stable identifier the template references via
  `$images.<name>`. Hyphens are allowed (`romm-db`).
- `repo` — the pull reference (`rommapp/romm` for Docker Hub,
  `ghcr.io/org/img` for GHCR).
- `default_tag` — used when the user has not picked a version.

Each entry becomes a real `DockerImageInstall` at construction: real registry
tag discovery, a version picker in the GUI, and a recorded selection file.
That is what makes "the user picks `rommapp/romm:2.9.1` in the configure
panel" a first-class operation instead of a template edit.

**Rule: if an image appears in the template, it must be declared here.**
The loader enforces it: a template `image:` line that is not
`$images.<declared name>` is rejected at load time, with the offending
line named. (A `build:` target is unaffected — there is no image to pull
and no version to pick.) The rule exists because the two halves of the
service read different lists: the **availability check** reads the
images of the rendered template, while the **install axis** is built from
the *declared* ones. An undeclared image would therefore be required by
the service and fetchable by no install button — the service could never
become available from the UI, silently, forever.

Note that `start()`'s `docker compose pull` *does* fetch every image in
the file, declared or not — that is why the stack can be brought up by
hand. What an undeclared image breaks is the install axis: the UI cannot
fetch it, so the service never reaches the "available" state the Start
button depends on.

### Installing a multi-image stack

The Status page's **Install** button installs *the service* — every image
the stack needs, not just the first one (ADR-049). For a two-image stack
like ROMM that means two pulls; for paperless-ngx, three; for immich,
four.

The install is a single session: the images are pulled in order, each
one at its recorded version when the operator has pinned one on the
Images page, and the ones already on disk are skipped (so a partial
install resumes). The outcome — success or failure — stays on the page
until it is dismissed, and a failure names the image that failed and the
reason.

The **Images page** keeps its own job: one section per image, where the
operator picks a tag, installs, updates or uninstalls a single image.

### The template

`compose_template` is the entire `docker-compose.yml` body, written as a YAML
block scalar. It is populated by the **standard `$placeholder` mechanism** —
there is no second templating language, no `{{ }}`. The same markers you know
from single-container specs work inside the template string:

- `$state_dir`, `$data_dir`, `$vault_path`, `$media_vault_path`, `$log_dir`,
  `$cache_dir`, `$config_dir` — the context paths
- `$hostname` — the worker host's sanitised hostname (stable across container
  recreations)
- `$base_domain` — the cluster's public base domain (`no-base-domain` when the
  worker has no `GENESIS__BASE_DOMAIN`)
- `$options.<name>` — every option in the `options:` block
- `$images.<name>` — the image markers (the one compose-specific marker)

### Single source of truth for the port

Compose specs have no `container:` block, so the port is declared in one of
two places — and both are read against the template.

**The single-port form.** Declare a `listen_port` **option** and bind it in
the template (`"$options.listen_host:$options.listen_port:8080"`); the loader
derives the runtime port (health probe, web UI endpoint) from the *resolved
option*, so the probe and the container can never desync — including when the
user overrides the port in the configure panel. Top-level `listen_port` on
the spec is a fallback for services without a port option.

The option may also carry a `$auto_port.<name>` marker, in which case the
framework allocates the host port at start time and the template publishes
the allocation (ADR-043 — see
[the declarative-services tutorial](declarative-services.md#auto-port-placeholders-auto_portname)).
The loader rejects a compose spec whose runtime port is a marker the
template does not publish: the health probe would watch a port the stack
never binds.

**The `ports:` block.** A stack that publishes more than one port declares
them in a top-level `ports:` list. The block *declares* what the template
*publishes* — the same relationship the spec already has with `images:`:

```yaml
ports:
  - label: ui
    primary: true
    host: $options.listen_port   # the published host port
    container: 8080              # the port inside the container
```

- `host` is the **published host port** — the middle field of
  `"$options.listen_host:$options.listen_port:8080"`. It may be a fixed
  integer, `$options.<name>` (the resolved option value) or an
  `$auto_port.<name>` marker. A marker has no number at load time, so the
  loader cannot compare it: the template must publish the *same* marker
  (`"0.0.0.0:$auto_port.ui:8080"`), or the stack binds a different port than
  the block declares.
- `container` is the port **inside** the container — the last field of the
  same entry. It defaults to `host` when `host` is a fixed integer.
- the primary port is the runtime port: the health probe and the web-UI
  endpoint follow it.

With a block present the **top-level `listen_port` must be absent** — the
port is declared in one place. The `listen_port` *option* may stay: it is the
user-facing knob the template publishes.

**The loader checks the template against the declared ports.** It parses the
resolved template, collects the published **host** ports and compares them
with the declared ones; a mismatch fails the load with both sets in the
message. The check is best effort — a template it cannot parse is not
checked, and a declared marker port (no number yet) skips the comparison.

The full field list and the rule set are in
[the declarative-services tutorial](declarative-services.md#declared-ports-and-the-canonical-name-adr-051).

### Declaring several ports

A stack that publishes more than one port declares them all. The shipped
`genesis-productivity` stack is the example — the Streamlit UI on 3000 and the
FastAPI server on 8765:

```yaml
canonical_name: genesis

ports:
  - label: ui
    primary: true
    host: $options.listen_port
    container: 3000
  - label: api
    host: $options.api_port
    container: 8765

compose_template: |
  version: "3.8"
  services:
    app:
      image: $images.app
      ports:
        - "$options.listen_host:$options.listen_port:3000"   # the UI port
        - "$options.listen_host:$options.api_port:8765"      # the API port

options:
  listen_host:
    type: string
    default: "0.0.0.0"
  listen_port:
    type: port
    default: 3000
  api_port:
    type: port
    default: 8765
```

Three facts to keep straight:

- the block's `host` values are the **published host ports** — the middle
  field of `"$options.listen_host:$options.listen_port:3000"`;
- the `container` values are the ports **inside** the container — the last
  field of the same entry;
- the loader fails the load when the two halves disagree: *"the service
  publishes ports [3000, 8765] in its compose template but declares
  [3000]"*.

The primary port is the runtime port — the health probe and the web-UI
endpoint follow it, so the UI is the one the framework watches.

Bootstrap-test it like any other spec:

```python
from pathlib import Path
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.services import load_service_spec

ctx = service_ctx(Path("/tmp"), name="genesis-productivity")
svc = load_service_spec(
    Path("genesis_worker/services/_declarative/genesis-productivity.yaml"), ctx=ctx
)
assert [(p.label, p.primary) for p in svc.service_ports()] == [("ui", True), ("api", False)]
assert svc.config.listen_port == 3000
assert svc.declared_host_ports() == (3000, 8765)
```

## Two-phase placeholder resolution

This is the one genuinely new idea in compose specs, and it's worth
understanding before writing a template.

**Phase 1 — load time** (same as every other declarative service). When
`load_service_spec` runs, *every* placeholder in the template is resolved
against the service context and the merged options. After loading, the stored
template contains concrete paths, the user's actual option values, and exactly
one kind of marker left: `$images.<name>`. Those markers are deliberately
left intact, because the thing they resolve to — the user's recorded version
selection — is not known at load time; it can be changed in the GUI at any
point without re-loading the spec.

**Phase 2 — render time.** On every `start()`, the service builds the
effective refs (`recorded selection, else default_tag`) and runs the *same*
`resolve_placeholders` engine over the stored template with an
`images={name: "repo:tag"}` table. The result is the final `docker-compose.yml`,
written to `<state_dir>/compose/docker-compose.yml` verbatim.

The consequence for you as an author: **a user's GUI version pick reaches the
running stack on the next start, with no code change and no spec reload.**
That's the whole reason phase 2 exists.

Everything else in the template is final after load. If you write a marker
that resolves to nothing (a typo, an option you forgot to declare), it
survives to the rendered file as a literal `$typo` string — the engine never
silently drops markers. Catch it in the bootstrap test below, not at 2am.

## Options: user-tweakable knobs in the template

The mechanics are identical to `kind: docker` — see
[`declarative-services.md` → Options block](declarative-services.md#options-block).
The compose-specific part is simply *where the substituted values land*:
inside the template string.

```yaml
options:
  db_password:
    type: string
    default: "changeme"
    ui_help: Change this to a strong unique password before starting
    ui_group: Database
  roms_dir:
    type: path
    default: "$media_vault_path/romm/roms"
    ui_group: Storage

compose_template: |
  ...
      environment:
        DB_PASSWD: "$options.db_password"   # -> the user's value at load
        DB_NAME: $options.db_name            # -> "romm" (or the override)
      volumes:
        - $options.roms_dir:/romm/library/roms   # -> /home/<user>/media/romm/roms:/romm/library/roms
```

Notes that matter when writing compose templates:

- **Option defaults can be markers.** `roms_dir`'s default
  `"$media_vault_path/romm/roms"` is resolved before it's used as a lookup value,
  so `$options.roms_dir` in the template resolves to the concrete path —
  never to another marker.
- **The template is a string, so everything lands as a string.** A lone
  `$options.some_bool` in the template gets stringified during substitution.
  For env values, quote booleans in the compose YAML
  (`ROMM_FRONTEND: "1"`) so compose parses them as you intend.
- **`mount_map` options** (the free-form bind-mount tail) are a docker-kind
  feature; a compose service declares its volumes directly in the template.
  The `env_map` option works for both kinds — see below.

## The environment: the user's `extra_env` reaches the container

A template can only name the environment variables it knows. The long tail of
upstream env vars — ROMM's metadata providers (`SCREENSCRAPER_USER`,
`IGDB_CLIENT_ID`, …), photoprism's thirty, every image's own knobs — has no
place in a template that would need an edit per variable.

For the compose kind the framework delivers that long tail through a
**framework-managed env file** (ADR-053):

```yaml
env_file: "$state_dir/romm.env"        # the spec declares the path

options:
  extra_env:
    type: env_map
    default: {}
    ui_label: Metadata provider credentials
    ui_group: Metadata providers

compose_template: |
  services:
    romm:
      env_file:
        - $state_dir/romm.env            # the template references it
```

The user fills the map in the **configure** panel (a text area, one
`KEY=VALUE` per line — ADR-059; the values land in
`<config_dir>/services/<name>.overrides.json`). The
framework writes the map to the declared file before the stack comes up —
mode `0600`, atomically — and compose hands every entry to the container.

Rules worth knowing:

- **The declared file must be the one the template references.** The loader
  rejects a spec whose `env_file` the template does not read, and a spec
  with an `extra_env` option and no `env_file` at all — the user's vars
  would be silently dropped.
- **A variable the user did not set is absent** from the container, not an
  empty string.
- **The template's `environment:` block wins.** Compose gives
  `environment:` precedence over `env_file:`, so the typed knobs
  (`DB_PASSWD`, `ROMM_FRONTEND`) keep priority over a map entry with the
  same name. (The docker kind is the other way round — ADR-036 §5 — because
  the framework builds that command line itself.)
- **Values round-trip exactly.** The file is written in compose's own
  env-file syntax: a double-quoted value, with `\`, `"`, `$` and the
  control characters escaped the way compose unescapes them.

The compose *process* environment (the template's `$VAR` interpolation
source) still carries the user's map, so the list form remains available as
a fallback:

```yaml
environment:
  - SCREENSCRAPER_USER
  - SCREENSCRAPER_PASSWORD
```

That form needs no framework support, but the set of forwardable names is
frozen in the template — a provider ROMM adds later needs a YAML edit. The
env file is the form that scales.

## Running as a specific user

Compose has no framework-level notion of the container's identity: a service
runs as its image's default user unless the template says otherwise. Many
upstream images run as root, and then everything they write into a
bind-mounted host directory is root-owned — the operator cannot manage their
own files.

Two halves fix it:

1. **The service declares the uid/gid** in the template's own `user:`
   directive:

   ```yaml
   compose_template: |
     services:
       romm:
         user: "$options.puid:$options.pgid"    # 1000:1000 by default
   ```

   `puid` / `pgid` are ordinary `int` options, so an operator whose host uid
   differs can set them. Pick a uid that owns the paths the container writes
   to *inside* the image (ROMM's own `romm` user is 1000:1000 and owns
   `/romm` and `/redis-data`).

2. **The framework creates the bind-mount targets** before Docker sees them,
   so Docker never creates them as root. A compose spec declares its mounts
   inside the template, which means the framework's volume pre-creation
   (`_ensure_volume_dirs`) has nothing to walk — the `ensure_writable_dir`
   pre-start hook names the paths instead:

   ```yaml
   pre_start_hooks:
     - kind: ensure_writable_dir
       target: "$options.roms_dir"
       uid: "$options.puid"
       gid: "$options.pgid"
       mode: "0o775"
   ```

   The hook creates the directory as the host user and chowns it to the
   container's uid when the worker is privileged enough; when it is not, the
   declared mode bounds the fallback.

Note that the hook also resets the directory's mode to `0755` once it could
chown it — a custom mode on a directory the hook owns is not kept.

## Worked example: ROMM

ROMM (`romm.yaml`, shipped) is a two-container stack: the web app and a
PostgreSQL database. The full file:

```yaml
version: 1
kind: compose
name: romm
display_name: ROMM
description: Self-hosted ROM library manager
category: media

capabilities:
  can_generate_config: false
  can_export_for_agent: false
  can_serve_llm: false
  can_serve_image: false
  can_train_models: false
  has_web_ui: true
  can_install: true

resource_estimate:
  vram_bytes_typical: 0
  vram_bytes_min: 0
  cpu_cores_recommended: 2

compose_version: "3.8"
health_probe_path: /

# Port 8101 — 8080 is taken by llama-swap on this host.

# The framework-managed env file the user's `extra_env` map is written to.
env_file: "$state_dir/romm.env"

images:
  - name: romm
    repo: rommapp/romm
    default_tag: latest
  - name: romm-db
    repo: postgres
    default_tag: 16-alpine

# Every bind-mount target is created by the worker (as the host user)
# before Docker sees them; the signing key is created once and never
# rewritten.
pre_start_hooks:
  - kind: ensure_writable_dir
    target: "$options.roms_dir"
    uid: "$options.puid"
    gid: "$options.pgid"
    mode: "0o775"
  - kind: ensure_writable_dir
    target: "$options.bios_dir"
    uid: "$options.puid"
    gid: "$options.pgid"
    mode: "0o775"
  - kind: ensure_writable_dir
    target: "$options.assets_dir"
    uid: "$options.puid"
    gid: "$options.pgid"
    mode: "0o775"
  - kind: ensure_writable_dir
    target: "$options.resources_dir"
    uid: "$options.puid"
    gid: "$options.pgid"
    mode: "0o775"
  - kind: ensure_writable_dir
    target: "$state_dir/config"
    uid: "$options.puid"
    gid: "$options.pgid"
    mode: "0o775"
  - kind: ensure_persistent_token
    target: "$state_dir/romm_auth_secret"
    mode: "0o600"
    generator: random_hex_32

compose_template: |
  version: "3.8"
  services:
    romm:
      image: $images.romm
      container_name: romm
      restart: unless-stopped
      user: "$options.puid:$options.pgid"
      ports:
        - "$options.listen_host:$options.listen_port:8080"
      env_file:
        - $state_dir/romm.env
      environment:
        ROMM_DB_DRIVER: postgresql
        DB_HOST: romm-db
        DB_PORT: "5432"
        DB_USER: $options.db_user
        DB_PASSWD: "$options.db_password"
        DB_NAME: $options.db_name
        ROMM_FRONTEND: "1"
        ROMM_AUTH_SECRET_KEY_FILE: "/romm/secrets/auth_secret"
      volumes:
        - $options.roms_dir:/romm/library/roms
        - $options.bios_dir:/romm/library/bios
        - $options.assets_dir:/romm/assets
        - $options.resources_dir:/romm/resources
        - $state_dir/config:/romm/config
        - $state_dir/romm_auth_secret:/romm/secrets/auth_secret:ro
      healthcheck:
        test: ["CMD", "wget", "--spider", "-q", "http://localhost:8080/health"]
        interval: 10s
        timeout: 5s
        retries: 5
        start_period: 30s

    romm-db:
      image: $images.romm-db
      container_name: romm-db
      restart: unless-stopped
      environment:
        POSTGRES_DB: $options.db_name
        POSTGRES_USER: $options.db_user
        POSTGRES_PASSWORD: "$options.db_password"
      volumes:
        - $state_dir/db:/var/lib/postgresql/data
      healthcheck:
        test: ["CMD", "pg_isready", "-U", "$options.db_user"]
        interval: 10s
        timeout: 5s
        retries: 5

options:
  listen_host:
    type: string
    default: "0.0.0.0"
    ui_label: Listen host
    ui_group: Network
  listen_port:
    type: port
    default: 8101
    ui_label: Web UI port
    ui_group: Network
  roms_dir:
    type: path
    default: "$media_vault_path/romm/roms"
    ui_label: ROMs directory
    ui_group: Storage
  bios_dir:
    type: path
    default: "$media_vault_path/romm/bios"
    ui_label: BIOS directory
    ui_group: Storage
  assets_dir:
    type: path
    default: "$media_vault_path/romm/assets"
    ui_label: Assets directory
    ui_group: Storage
  resources_dir:
    type: path
    default: "$media_vault_path/romm/resources"
    ui_label: Resources directory
    ui_group: Storage
  db_name:
    type: string
    default: "romm"
    ui_label: Database name
    ui_group: Database
  db_user:
    type: string
    default: "romm"
    ui_label: Database user
    ui_group: Database
  db_password:
    type: string
    default: "changeme"
    ui_label: Database password
    ui_help: Change this to a strong unique password before starting
    ui_group: Database
  puid:
    type: int
    default: 1000
    ui_label: User ID (PUID)
    ui_group: Permissions
  pgid:
    type: int
    default: 1000
    ui_label: Group ID (PGID)
    ui_group: Permissions
  extra_env:
    type: env_map
    default: {}
    ui_label: Metadata provider credentials
    ui_group: Metadata providers
```

Note the port model: ROMM publishes one port, so it uses the single-port
form — the `listen_port` option the template binds is also the runtime port.
A stack that publishes a second port declares a `ports:` block instead — see
[Declaring several ports](#declaring-several-ports).

Note the storage model: the media vault is the single source of truth.
`$options.roms_dir` mounts at `/romm/library/roms` — the *roms* collection
inside ROMM's library, whose root stays `/romm/library`. ROMM has two
storage concepts — the library (where UI uploads and managed files live)
and the scanned directories (an optional read-mostly source for Import).
Mounting the vault's ROM collection makes the vault the single source of
truth: uploads and scan results both land in `~/media/romm/roms`. The
earlier `$state_dir/library` + `$options.roms_dir:/romm/roms` split put
uploads in XDG state and left the vault empty — confusing, and it fought
the vault-as-source-of-truth principle. The other two vault directories
have their own mounts — `$options.assets_dir` at `/romm/assets` (save
states) and `$options.resources_dir` at `/romm/resources` (scrapped
artwork) — so they survive the container; the config directory is service
state, not media, and stays in `$state_dir/config`.

Note also the permission model: the image runs as root by default, so the
app container declares `user: "$options.puid:$options.pgid"` and the
`ensure_writable_dir` hooks create the bind-mount targets as the host user
— without them Docker would create them as root and the library would be
unusable by its owner.

Trace one line through both phases:

- `"$options.listen_host:$options.listen_port:8080"` → load →
  `"0.0.0.0:8101:8080"` (concrete in the stored template) → render →
  unchanged.
- `image: $images.romm-db` → load → unchanged (deliberate) → render →
  `image: postgres:16-alpine`, or `postgres:<picked-tag>` if the user
  installed a specific version from the GUI.

## Bootstrap-test before merging

Same pattern as the single-container tutorial, plus render-phase checks:

```python
from pathlib import Path
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.services import load_service_spec

ctx = service_ctx(Path("/tmp"), name="romm")
svc = load_service_spec(Path("genesis_worker/services/_declarative/romm.yaml"), ctx=ctx)

# Load phase: concrete paths and options, image markers still present.
t = svc.config.compose_template
assert "$state_dir" not in t and "$options.listen_port" not in t
assert "$images.romm" in t and "$images.romm-db" in t
assert "0.0.0.0:8101:8080" in t

# Render phase: every marker gone, effective refs present.
rendered = svc._rendered_template()
assert "$images." not in rendered
assert "$options." not in rendered
assert "$state_dir" not in rendered
assert "image: rommapp/romm:latest" in rendered
assert "image: postgres:16-alpine" in rendered
assert "/tmp/media-vault/romm/roms:/romm/library/roms" in rendered  # vault is the store
assert "/tmp/media-vault/romm/assets:/romm/assets" in rendered  # save states
assert "/tmp/media-vault/romm/resources:/romm/resources" in rendered  # artwork
assert 'user: "1000:1000"' in rendered  # the host user, not root
assert str(svc.config.env_file) in rendered  # the env file the template reads

# The install axis covers the whole stack (ADR-049) — the Status page's
# Install button fetches every one of them.
assert [i.name for i in svc.installs()] == ["romm:romm", "romm:romm-db"]

# Port override flows through to both the template and the runtime config.
ctx2 = service_ctx(Path("/tmp"), name="romm", options={"listen_port": 9090})
svc2 = load_service_spec(Path("genesis_worker/services/_declarative/romm.yaml"), ctx=ctx2)
assert svc2.config.listen_port == 9090
assert "0.0.0.0:9090:8080" in svc2.config.compose_template

# A stack that declares a `ports:` block reports its ports: the labels,
# the primary flag and the endpoints.
ctx3 = service_ctx(Path("/tmp"), name="genesis-productivity")
svc3 = load_service_spec(
    Path("genesis_worker/services/_declarative/genesis-productivity.yaml"), ctx=ctx3
)
assert [(p.label, p.primary) for p in svc3.service_ports()] == [("ui", True), ("api", False)]
assert svc3.config.listen_port == 3000
assert svc3.declared_host_ports() == (3000, 8765)
```

The `assert "$images." not in rendered`-style checks are your guard against the
surviving-marker failure mode — a typo'd placeholder that no test would
otherwise notice until the rendered compose file ships a literal `$typo`.

Then, as with every declarative service: add the spec to
`_BUILT_IN_SPECS` in `tests/test_declarative_specs.py`, add the service name
to `tests/test_services_registry.py`, and run the four gates
(`pytest`, `pyright`, `ruff check`, `ruff format --check`).

## What you don't do

- No `DockerComposeService` subclass, no `options.py` companion, no
  framework code. The YAML **is** the plugin.
- No `build:` targets in the template — the framework's versioning story
  (registry tags, GUI picker, recorded selection) only covers pullable
  images. If the upstream stack builds an image, that's a Python plugin.
- No second templating layer. If you find yourself wanting `{{ }}`
  conditionals ("only include this service when auth is enabled"), the answer
  is usually an option with two possible values, not a conditional template.
  When that's not enough, the service graduates to Python.
