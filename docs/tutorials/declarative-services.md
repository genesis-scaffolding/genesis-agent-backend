# Adding a service declaratively

The Genesis Worker ships with a **declarative service template** (ADR-035) that
lets you add a new service by writing one YAML file under
`services/_declarative/`. No Python plugin, no subclass, no framework code to
write. The loader reads the YAML, resolves `$variable` substitutions against
the runtime context, and constructs the `InferenceService` for you.

For almost every docker-backed service we ship — bifrost, crawl4ai, sillytavern
— this is the right path. Python plugins still exist for the rare cases that
need them (cptr is the one example, because it monkey-patches the installed
binary's site-packages post-install). When in doubt, try YAML first.

## When to use YAML vs Python

Use YAML when the service is:

- A docker image with a standard HTTP/web UI
- Configured via env vars + bind mounts
- Has a health endpoint the framework can probe

Drop to Python (subclass `DockerService` or `UvService`) when you need:

- Custom post-install logic that runs before the binary starts
  (cptr patches `pi-agent`'s timeout — there's no YAML expression for that)
- A non-trivial installable that isn't a `docker pull` or `uv tool install`
- Service-specific lifecycle that doesn't fit the docker / uv split
- Dynamic discovery of versions (the built-in `DockerImageInstall` reads from
  the docker registry; if your image needs GitHub release tracking or a
  custom registry client, Python is the answer)

## Where it goes

```
genesis_worker/services/_declarative/
├── bifrost.yaml
├── crawl4ai.yaml
└── sillytavern.yaml
```

The filename **must equal the spec's `name:` field** — `bifrost.yaml` must
declare `name: bifrost`. The loader asserts this at construction time
(`path.stem != spec.name` is a hard error) so the "I renamed one but not the
other" mistake fails loud.

The directory itself must stay empty of Python — only `__init__.py` (which
must be empty, no imports) is allowed. `test_plugin_boundary.py` AST-walks
the directory and rejects any other modules. YAML files are invisible to the
plugin-boundary check, which is the point.

## The skeleton

Every declarative spec starts from this skeleton:

```yaml
version: 1                # schema version; 1 is the only value today
kind: docker              # docker | uv — see "Two backends" below
name: my-service          # must equal the filename without .yaml
display_name: My Service  # shown in the UI
description: Short blurb  # shown in the Service Catalog (~25-30 chars)
category: llm             # LLM | IMAGE | CHAT | CRAWLER | MEDIA | UTILITY | OTHER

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
  cpu_cores_recommended: 1

image:                     # docker-only; ignored for kind: uv
  repo: org/image-name
  tag: latest
  install_name: my-service
  source_url: https://hub.docker.com/r/org/image-name

container:                 # docker-only
  name: my-service         # container name as it appears in `docker ps`
  listen_host: 0.0.0.0
  listen_port: 8080        # legacy single-port form; omit when `ports:` is present
  internal_port: 8080      # legacy single-port form; omit when `ports:` is present
  extra_ports: []          # legacy single-port form; omit when `ports:` is present
  health_probe_path: /     # path the framework probes to confirm "RUNNING"
  web_ui_path: /           # appended to listen_address for the "Open Web UI" button
  restart_policy: unless-stopped
  shm_size: null           # optional; e.g. "1g" for browser-like containers
  puid_default: true       # inject PUID/PGID env vars so the container runs as the host user
  pgid_default: true

env: {}                    # environment variables (see "The $variable substitution")
volumes: {}                # bind mounts (host -> container)
canonical_name: null       # optional; see "Declared ports and the canonical name"
ports: null                # optional; see "Declared ports and the canonical name"
pre_start_hooks: []        # optional; see "Pre-start hooks"
auth: null                 # optional; see "Auth (operator secrets)"
ui:
  status_panels: []        # optional; see "UI panels"
options: {}                # optional user-editable settings (see "Options")
```

`version`, `kind`, `name`, `display_name`, `capabilities`, `resource_estimate`
are required. Everything else has sensible defaults.

## Declared ports and the canonical name (ADR-051)

A service declares its routable ports in one of two forms.

**The single-port form** — one port, no role label:

| Kind | Where the port is declared |
|---|---|
| `docker` | `container.listen_port` (the host port) + `container.internal_port` (the port inside the container) |
| `uv` | the top-level `listen_port` |
| `compose` | the `listen_port` option the template publishes |

**The `ports:` block** — for a service that publishes more than one port, or
that wants to name the role of its port:

```yaml
canonical_name: genesis        # the cluster-wide label (see below)

ports:
  - label: ui                  # the port's role
    primary: true              # exactly one primary per service
    host: $options.listen_port # the host port a client connects to
    container: 3000            # the port inside the container
  - label: api
    host: $options.api_port
    container: 8765
```

Nineteen of the twenty-one shipped specs use the single-port form;
`genesis-productivity` and `genesis-agent-context` declare a `ports:` block.

### The block, field by field

| Field | Type | Default | Meaning |
|---|---|---|---|
| `ports` | list | absent | The service's routable ports, in declaration order. Absent = the single-port form. |
| `ports[].label` | string | `null` | The port's role (`ui`, `api`, …). Optional for a one-port service, required for a multi-port one. A DNS label. The vocabulary is open — a new role (`mcp`, `grpc`, `metrics`) needs no framework change. |
| `ports[].primary` | bool | `false` | Exactly one entry per service is the primary — the port that carries the service's bare name. |
| `ports[].host` | int, or a marker | — | The host port a client connects to. A fixed integer, `$options.<name>` (the resolved option value), or `$auto_port.<name>` (allocated at start time). |
| `ports[].container` | int | `host` | The port inside the container. Defaults to `host` when `host` is a fixed integer; mandatory when `host` is a marker (docker). |
| `canonical_name` | string | `null` | The cluster-wide, node-independent label the service answers to. A DNS label. |

### What the loader derives

| Kind | The primary port | The other ports |
|---|---|---|
| `docker` | `config.listen_port` (the host port) and `config.internal_port` (the container port) | `config.extra_ports` — one entry per non-primary port |
| `compose` | `config.listen_port` — the health-probe / web-UI port | the compose template publishes them |
| `uv` | `config.listen_port` | — the uv kind publishes one port |

The runners are unchanged: the loader derives the runtime fields from the
block, so no runner learns about `ports:`.

### The rules the loader enforces

1. **Exactly one primary.** A block with zero or two primaries is a load-time
   error.
2. **Distinct labels.** Two ports of one service may not share a label.
3. **Every port of a multi-port service is labelled.** The labels are what
   keep the per-port hostnames apart.
4. **Labels are DNS labels** — lowercase `[a-z0-9-]`, no leading or trailing
   dash, at most 63 characters.
5. **Distinct host ports** within one service.
6. **The uv kind declares at most one port** — its runner publishes one.
7. **`canonical_name` is a DNS label**, when present.
8. **For the compose kind, the template must publish the declared ports.**
   The template is the mechanism that publishes; the `ports:` block declares
   what it publishes. The loader compares the resolved template's published
   host ports with the declared ones and fails the load on a mismatch. The
   check is best effort: a template it cannot parse is not checked, and a
   declared marker port (no number yet) skips the comparison — the template
   must publish the same marker.
9. **A docker port whose host is a marker must declare its `container:`
   port.** The container port cannot default to a port that is not allocated
   yet.
10. **Declare the port in one place.** `ports:` present ⇒ the legacy fields
    are absent (`container.listen_port`, `container.internal_port`,
    `container.extra_ports` for docker; the top-level `listen_port` for uv
    and compose). `ports:` absent ⇒ the legacy field is required where the
    kind has one (`container.listen_port` for docker, `listen_port` for uv) —
    a docker or uv spec that declares no port at all is an error. An empty
    `ports:` block is an error.

The single-port form is a first-class shorthand, not a deprecated path: the
loader synthesises the one implicit port (the existing listen port, with no
role label), so the framework sees exactly one port either way. The specs
that use it need no edit, and their derived hostnames do not change.

### Where the values come from

`host:` takes its value from the two placeholder sources:

- **`$options.<name>`** resolves to the **merged** option value — the YAML
  default plus the user's override. A configure-panel change moves the
  declared host port *and* the port the compose template publishes, because
  both read the same option: the probe and the container cannot desync.
- **`$auto_port.<name>`** asks the allocator for a host port at start time.
  The marker is a use site of its own (two entries may not share a marker
  name), it is materialised when the service starts, and it is **not** a
  reserved fixed port — the allocator keeps off the ports a service declares
  as fixed integers. See
  [Auto-port placeholders](#auto-port-placeholders-auto_portname).

### The canonical name

`canonical_name:` is the cluster-wide, node-independent label the service
answers to — `genesis` for `genesis-productivity`, `ntfy` for `ntfy`.
Declaring it **asserts that the service is cluster-wide and single-instance**:
the orchestrator grants that name only while exactly one live instance of the
service exists, and withholds it from every instance when a second one
appears. The worker never composes a hostname (the base domain belongs to the
orchestrator) — it declares a label, and the orchestrator turns it into
`<label>.<domain>` for the primary port and `<portlabel>-<label>.<domain>`
for the others.

### What the declaration buys you

The worker reports both fields on `GET /v1/services`: `canonical_name` and
`ports` — one entry per port, with its label, its primary flag and the
endpoint the service answers on (`null` while the service is not running).
The orchestrator turns the labels into hostnames and grants the canonical
name only while one live instance exists. See
[the orchestrator service-control note](../notes/orchestrator-service-control.md)
for the read-side contract.

## Two backends: `kind: docker` vs `kind: uv`

`docker` is the common case — a container image that the worker pulls and runs
behind `DockerContainer`. `uv` is for `uv tool install`-managed binaries that
run in a tmux session on the host (cptr is the only built-in user today).

The fields under `image:` and `container:` only apply to `kind: docker`.
For `kind: uv`, the equivalent fields are:

```yaml
kind: uv
package_name: pkg-name     # `uv tool install <this>`
binary_name: binary-name   # the binary's name on PATH
command: []                # args appended after the binary
install_env: {}            # env vars for the install session
command_env: {}            # env vars exported before the command runs
listen_host: 0.0.0.0
listen_port: 8080
health_probe_path: /
session_name: my-service   # tmux session name; defaults to `name`
```

The uv kind may declare a one-entry `ports:` block instead of `listen_port`
(the uv runner publishes one port, so the block may hold only one entry).

Everything in this doc applies to `kind: docker`. The uv path is the same shape
but with different lifecycle internals.

A third kind, `kind: compose`, covers multi-container stacks (app + database).
See [`declarative-compose-services.md`](declarative-compose-services.md).

## The `$variable` substitution

This is the part that makes the YAML powerful. Anywhere a string value can
appear in the spec, you can write a `$placeholder` and the loader substitutes
it before constructing the service. The placeholder is gone from the runtime
— by the time the framework boots the container, every `$variable` has been
replaced with a concrete value.

### Path placeholders (six total)

| Placeholder | Resolves to | Example (in a YAML) |
|---|---|---|
| `$state_dir` | `<xdg-state>/<service-name>` | `target: "$state_dir/api_token"` |
| `$data_dir` | `<xdg-data>/<service-name>` | `/app/data: "$data_dir/data"` |
| `$vault_path` | the user's model vault directory | (rarely used; for tools that read the catalog) |
| `$media_vault_path` | the user's media vault directory (default `~/media`) | `/photoprism/originals: "$media_vault_path"` |
| `$log_dir` | `<xdg-log>/<service-name>` | `LOG_PATH: "$log_dir/app.log"` |
| `$cache_dir` | `<xdg-cache>/<service-name>` | `CACHE_PATH: "$cache_dir"` |
| `$config_dir` | `<xdg-config>/<service-name>` | `CONFIG_FILE: "$config_dir/settings.json"` |

XDG base directories come from the framework's settings (`Settings.paths.*`)
which the registry populates per-service when it walks the YAMLs. None of these
paths are framework magic — they're the same paths the Python plugins get.

### Host and domain placeholders

| Placeholder | Resolves to | Example (in a YAML) |
|---|---|---|
| `$hostname` | the worker host's sanitised hostname | `hostname: "$hostname"` |
| `$base_domain` | the cluster's public base domain | `URL: "https://ntfy.$base_domain"` |

**`$hostname`** is the worker's own host name — the node knows it, so
nothing seeds it. The loader takes the first dot-separated label,
lowercases it, replaces every character outside `[a-z0-9-]` with `-`, and
trims the `-`s. `Alpha.Example.com` becomes `alpha`; an empty or
unsanitizable name becomes `localhost`. The policy is the one
`genesis-productivity` uses for its default ntfy topic, so a containerised
service and a host install derive the same topic.

**`$base_domain`** comes from the worker's `GENESIS__BASE_DOMAIN`
environment key (`Settings.base_domain`). The cluster's orchestrator seeds
it from the fleet's ingress domain; the key is optional. When it is unset
or blank, `$base_domain` resolves to `no-base-domain` — so a rendered URL
reads `https://ntfy.no-base-domain`, visibly wrong, instead of silently
naming an unrelated host.

### Option placeholders (`$options.<name>`)

```yaml
options:
  log_level:
    type: string
    default: "info"
  jwt_enabled:
    type: bool
    default: false
  listen_port_override:
    type: int
    default: 8080

env:
  LOG_LEVEL: "$options.log_level"        # -> "info" at construction
  CRAWL4AI_JWT_ENABLED: "$options.jwt_enabled"  # -> bool False
  PORT: "$options.listen_port_override"  # -> int 8080
```

The `$options.<name>` placeholder resolves against the **merged options**:
defaults from the YAML's `options:` block, plus any overrides the user has
set via the service's own override file (or the legacy flat user-overrides
env file). The merge happens once, at construction time. By the time the
container starts, the env var carries the user's value (or the YAML default
if they haven't customised).

**Type-preserving resolution.** This is the subtle part. The resolver returns
the option's *typed* value:

- `"$options.log_level"` (a YAML string placeholder, default `"info"`) →
  the string `"info"`.
- `"$options.jwt_enabled"` (default `false`) → the bool `False`. **Not** the
  string `"false"`.
- `"$options.listen_port_override"` (default `8080`) → the int `8080`.
  **Not** the string `"8080"`.

The single-placeholder case is what makes this work — the resolver sees
`"$options.jwt_enabled"`, fullmatches the `$options.X` pattern, looks up
the value, and returns it as-is. No string coercion.

**Mixed strings return strings.** If the placeholder is mixed with literal
text, the resolver falls back to regex substitution and you get a string:

- `LOG_PATH: "$state_dir/$options.subpath"` → string
  `"/.../state/<service-name>/<subpath>"` (the subpath is `str()`-ed inside
  the regex).

If you need a typed value, make the whole string be one placeholder.

### Auth placeholders

The `auth:` block supports `$options.X` in `enabled_option` and
`fallback_option`:

```yaml
auth:
  enabled_option: "$options.jwt_enabled"  # resolves to bool at construction
  fallback_option: "$options.api_token"   # resolves to str | None
  token_env_var: CRAWL4AI_API_TOKEN
  token_file: "$state_dir/api_token"
  token_file_mode: "0o600"
  token_generator: random_hex_32
```

The loader resolves `enabled_option` to the option's typed bool value and
stores it on `AuthConfig.enabled` as `bool | None`. Runtime code reads
`self.config.auth.enabled` directly — no `getattr` lookup, no string
reference, no "is this the right option name" surprises.

### Auto-port placeholders (`$auto_port.<name>`)

A `port` option may ask the framework for a host port instead of naming one:

```yaml
options:
  listen_port:
    type: port
    default: "$auto_port.listen"     # the framework allocates this one
```

The marker is a key in the existing `$` namespace — no second templating
language. It rides the loader's substitution rounds untouched and is
materialised into an allocated integer when the service starts (ADR-043).

**How it works.**

1. At load time the marker survives the substitution rounds, exactly the way
   `$images.<name>` does. The spec loads; nothing is allocated yet.
2. At start time — the moment the runtime command is built — the framework
   allocates a host port for the use site and writes the integer into the
   command. The container's port map, the rendered `docker-compose.yml`, or
   the tmux command line never sees a marker.
3. The allocation is persisted at `<state_dir>/port_allocations.yaml`:

   ```yaml
   allocations:
     metube:
       listen: 18000
   ```

   The file is the reason an allocation survives a worker restart: the
   container keeps running, and the framework's view of its port has to
   match.

**A running container's port is adopted.** The allocation is written when
the service starts — but a container that was already running when its spec
adopted the marker has no record, and the framework would report `starting`
with no endpoint forever. So the worker also *observes* the node: at startup
it reads the port bindings of the running containers it owns and records the
port each one publishes (ADR-045). The record is an ordinary record, so the
sticky rule keeps the port across the next restart. A stopped container
publishes nothing, so nothing is adopted from it, and a port another service
already holds is refused.

**The range.** `18000-18999`, outside the Linux ephemeral range, so the
kernel never hands one of these to an outbound connection. The range is a
constructor argument of the allocator, not a hard-coded constant.

**"Free" means free in the real world.** A candidate port is skipped when it
is allocated to another service, is the fixed port of a registered service
or of the framework itself (worker API 20985, worker UI 8501), is declared
by a container that is not ours, or is already bound on the host. The
allocation is sticky: the recorded port is reused on the next start as long
as it is still free — a service keeps its port across restarts.

**One marker name, one port.** Within a service, a marker name identifies one
port. Two *use sites* may not share a name — the loader rejects the spec and
names both. Two *references* to the same use site are fine, which is what
makes this work:

```yaml
options:
  listen_port:
    type: port
    default: "$auto_port.listen"
container:
  listen_port: $options.listen_port     # a reference, not a second use site
  internal_port: 8081                   # required: the container port can't default
```

A marker inside a `ports:` block is a use site of its own, so the block form
reads:

```yaml
ports:
  - label: ui
    primary: true
    host: $auto_port.ui      # allocated at start time
    container: 3000          # required: a marker cannot default the container port
```

Two entries may not share a marker name — the loader rejects the spec and
names both use sites.

A `port` option whose current value is a marker renders in the configure
panel as the allocated port plus an **assign automatically** checkbox. While
the checkbox is ticked, Apply writes nothing for that option, so the YAML
default — the marker — survives; unticking it and applying pins an ordinary
fixed port.

**Per-kind materialisation points.**

| Kind | Where the marker lives | Materialised at |
|---|---|---|
| `docker` | `container.listen_port`, `container.extra_ports[].host`, `ports[].host`, or the `port` option they reference | the `-p` map in `start()` |
| `compose` | the `port` option, referenced from `compose_template` as `$options.X`, `ports[].host`, or written literally in the template | the rendered `docker-compose.yml` |
| `uv` | the `port` option, referenced from `command`, `ports[].host`, or written literally in the command | the tmux command line |

A docker service that needs a second published port declares it — in the
legacy form:

```yaml
container:
  listen_port: $options.listen_port
  internal_port: 8081
  extra_ports:
    - container: 9000
      host: "$auto_port.api"
```

`container.extra_ports` is the legacy spelling of the same thing: it still
parses, it is superseded by the `ports:` block, and it gains no new members
(ADR-051). New specs use the block.

**The allocated port is observable** in three places that already exist: the
service's own `status()` / `web_ui_endpoint()`, the node-local registry file,
and the container's own port bindings. The HTTP API is unchanged.

### Where placeholders can appear

| Field | Placeholders supported? |
|---|---|
| `env.*` values | Yes |
| `volumes.*` values (host path) | Yes |
| `auth.token_file` | Yes |
| `auth.enabled_option`, `auth.fallback_option` | Yes (`$options.X` only) |
| `pre_start_hooks[].target` | Yes (resolved before the hook fires) |
| `image.repo`, `image.tag` | No — these are concrete image references |
| `container.listen_host`, `listen_port`, `internal_port`, `public_host` | Yes (`$options.X` only) — user-editable since ADR-036 |
| `container.listen_port`, `container.extra_ports[].host` | Yes — also `$auto_port.<name>` (ADR-043) |
| `ports[].host` | Yes — `$options.X` or `$auto_port.<name>` (ADR-043, ADR-051) |
| `compose_template` `environment:` keys | Yes — a quoted key may be an `$options.X` placeholder, so a string option can name a container variable (ADR-058) |

## Options block

User-editable settings live in `options:`. Each entry declares:

```yaml
options:
  <name>:
    type: <string|int|float|bool|path|port|env_map|mount_map|list[string]|list[int]|list[path]>
    optional: <true|false>     # adds | None to the type
    default: <value>            # used when no user override
    ui_label: "Display name"    # shown in the configure panel (optional)
    ui_help: "Tooltip text"     # shown next to the widget (optional)
    ui_group: "Network"         # section heading in the form (optional)
```

The type system is intentionally closed — exotic shapes (nested models,
custom validators) require a Python `options.py` companion file. For typical
env-var-style configuration the YAML DSL is enough.

Three new types landed in ADR-036:

- **`port`** — `int` constrained to `(0, 65536)`, or a `$auto_port.<name>`
  marker asking the framework to allocate the port (ADR-043). Use for
  `listen_port`, `internal_port`, and any other service-controlled port.
- **`env_map`** — `dict[str, str]`. A free-form map of additional env
  vars. The user populates key/value pairs through the configure panel —
  one `KEY=VALUE` per line in a text area (ADR-059); the user's map wins
  on collision with a YAML-declared knob in `env:`
  (ADR-036 §5 — the user picked the long tail deliberately). The compose
  kind is the other way round: there the typed knobs live in the
  template's `environment:` block, which compose gives precedence over
  the env file the map travels in (ADR-053).
- **`mount_map`** — `dict[str, Path]`. Same shape for bind mounts
  (container path → host path). Docker-kind only — a compose service
  declares its volumes in the template.

`optional: true` means "may be unset by the user". The Python type becomes
`<declared> | None`, and pydantic accepts `None` for the value.

A `string` option can name a container environment variable: write it as a
quoted key of the compose template's `environment:` block
(`"$options.dns_credential_env": "$options.dns_api_token"`). The compose
render refuses to write a file whose environment declares a variable with an
invalid name — an empty or malformed name would leave the container without
the variable it needs (ADR-058).

User overrides flow in via the service's own override file, which the
registry merges into `ctx.options` before the loader runs. So:

1. User sets `my_service.log_level: "debug"` in the service's overrides
2. Registry builds `ctx.options = {"log_level": "debug", ...}`
3. Loader does `options_model(**ctx.options)` → typed instance with overrides
4. `$options.log_level` resolves to `"debug"`

That file is the per-service JSON sidecar at
`<config_dir>/services/<name>.overrides.json` — it carries **every** option
of the service, scalars and maps alike, keyed by the option name
(ADR-057). The framework's flat `user-overrides.env` is for instance-wide
settings (paths, sources); it stays a read path for the legacy
`GENESIS_SERVICES__*` keys, so hand-written ones still work for services
the Configure panel has never touched.

The sidecar is **authoritative**: it is the store the configure panel
writes to, the store the orchestrator's `options` section is written to
(ADR-046), and the store a start re-reads. Edit it by hand and the next
start of that service picks the edit up (ADR-057) — the resolved values
are baked into `DockerServiceConfig.extra_env` at construction, so the
start rebuilds the instance when the sidecar changed.

This is why the user doesn't have to restart the worker to pick up changes
to **most** fields — but for `env` and `volumes` whose `$...` substitution
happens at construction, the user DOES need to restart the service on its
own page (the resolved values are baked into `DockerServiceConfig.extra_env`
at construction and re-resolved when the start finds the on-disk options
changed). The configure panel's **Apply**
button rebuilds the in-memory service; **Apply & restart** stops + starts
the container so the new config takes effect immediately (ADR-036).

## Pre-start hooks

Hooks fire after image-pull and before container start, in YAML-declared
order. The framework dispatches each entry by `kind` to a registered handler
in `genesis_worker/utils/services/hooks.py`. Three handlers ship today:

```yaml
pre_start_hooks:
  - kind: ensure_persistent_token
    target: "$state_dir/api_token"
    mode: "0o600"
    generator: random_hex_32

  - kind: seed_yaml_whitelist
    target: "$data_dir/config/config.yaml"
    key: whitelist
    extras: [100.64.0.0/10]
    disable_docker_hosts: true

  - kind: materialize_orchestrator_config
    target: "$data_dir/data/config.json"
    # format: json   # default; 'yaml' also supported
    # key: some_key  # optional; write config[key] instead of the whole body
```

`ensure_persistent_token` reads-or-creates a token file. Idempotent.
`seed_yaml_whitelist` writes a YAML whitelist key with loopback + docker
bridge gateway + host LAN subnets + Tailscale CGNAT + user entries. Also
idempotent — if the file already has a correct whitelist, it's a no-op.

`materialize_orchestrator_config` (ADR-038) writes the
`config` body the orchestrator POSTed to
`/v1/services/{name}/start` (or `/restart`) into the declared target
before the container boots. When no body is passed the hook is a no-op
and the service starts with its on-disk config (today's behaviour). The
freshly-started container reads the new file on launch. Bind-mount the
target into the container (e.g. `volumes: { /app/data: "$data_dir/data" }`)
so the service sees the freshly-written config.

The hook target is `$variable`-resolved at construction time, so the runtime
handler just reads an absolute path string. No `ctx.data_dir` /
`ctx.state_dir` lookups at hook time.

**Splitting one config body across several files.** A hook entry may
declare an optional `key`. When set, the handler writes `config[key]` —
one slice of the body — instead of the whole body, so several keyed
entries can consume ONE body and write several files:

```yaml
pre_start_hooks:
  - kind: materialize_orchestrator_config
    key: prometheus
    target: "$config_dir/prometheus.yml"
    format: yaml
  - kind: materialize_orchestrator_config
    key: targets
    target: "$config_dir/file_sd/targets.json"
    format: json
```

If `key` is set but the body doesn't carry it, the hook raises
`ValueError` and the start fails: a stale on-disk file must never be
picked up by accident because the new body happened to omit a key. With
`key` unset the behaviour is unchanged (the whole body is written).

**The `options` key — option values the orchestrator pushes**
(ADR-046). A config body may carry an `options` key: the values the
service's own options should take. The start path applies them to the
service's per-service override sidecar (the same store the Configure
panel writes to) and rebuilds the service, so the values the container
is rendered from are the pushed ones. A body without an `options` key
changes nothing.

```json
{
  "routes": { "http": { "routers": {} } },
  "options": {
    "dns_provider": "godaddyv3",
    "dns_api_token": "<the provider's personal access token>",
    "acme_email": "admin@example.com"
  }
}
```

`options` is never written to a file by a hook — only file-shaped keys
are. The service must be a YAML-declared service: the option schema and
the rebuild path only exist there.

**Adding a new hook kind** is one function in `utils/services/hooks.py`:

```python
@register("my_new_hook")
def _my_new_hook(entry: dict, ctx: PreStartHookContext) -> None:
    target = Path(entry["target"])  # already resolved
    # ... do the work ...
```

No spec change, no loader change, no YAML schema migration. The hook entry's
field shape is whatever you want — handlers parse their own fields from the
dict.

## Auth (operator secrets)

The `auth:` block describes a secret the operator has to supply to the
service: crawl4ai's `CRAWL4AI_API_TOKEN` is the canonical example, bifrost's
`BIFROST_SETUP_TOKEN` is the other (ADR-052). Declare `auth:`:

```yaml
auth:
  enabled_option: "$options.jwt_enabled"   # if true, JWT mode (no token needed)
  fallback_option: "$options.api_token"    # user-typed override beats the file
  token_env_var: CRAWL4AI_API_TOKEN
  token_file: "$state_dir/api_token"
  token_file_mode: "0o600"
  token_generator: random_hex_32
  label: "API token"                       # optional; heading on the status page
  usage: "Authorization header: `Bearer <token>`"  # optional; what to do with it
```

What this wires up:

1. **Token file persistence.** Declare an `ensure_persistent_token` hook with
   the same `target` as `auth.token_file` so the file exists at start time.
   The hook creates it (mode 0o600) if missing, leaves it alone if present.
2. **JWT mode bypass.** When `jwt_enabled` is true, the container is told
   `<token_env_var>_JWT_ENABLED=true` and no token is injected.
3. **Env injection.** When JWT mode is off, the container gets
   `<token_env_var>=<token>` where the token comes from the user-typed
   option, the on-disk file, or auto-generated 256-bit hex.

Don't try to express the token in the `env:` block — `start()` overwrites
the env var at runtime with the resolved token. The `auth:` block is the
source of truth.

`label` and `usage` are optional and default to empty, which means "keep the
framework's wording". Set them when the secret is not a bearer credential —
a Bifrost setup token is pasted into a dashboard form, so the panel must say
so:

```yaml
auth:
  token_env_var: BIFROST_SETUP_TOKEN
  token_file: "$state_dir/setup_token"
  token_file_mode: "0o600"
  token_generator: random_hex_32
  fallback_option: "$options.setup_token"
  label: "Setup token"
  usage: "Paste into Bifrost's Workspace → Config → Security → Setup token field."
```

With the `auth_token` panel opted in (`ui.status_panels`), the status page
shows the secret under the `label` heading with a copy button and the
`usage` line underneath — so the operator can copy it and paste it wherever
the service asks for it.

## UI panels

The status page for a docker service renders, in order:

1. **`service_info`** — mandatory. Carries install / start / stop buttons.
2. **`container_info`** — docker-specific. Shows container state, image, ports.
3. **`configure`** — auto-generated **dialog** for the service's
   user-editable options. The status page renders a single
   `Configure` button; clicking it opens a modal (`@st.dialog`)
   with one widget per option in `svc.config.option_specs`,
   grouped by `ui_group`. The form is intentionally modal so the
   status page stays focused on operational info (install /
   start / stop, container state, logs) and the dense form
   doesn't dump inline (ADR-036).

   **Apply** persists every option — scalars and maps alike — to the
   service's own override file
   (`<config_dir>/services/<name>.overrides.json`) and rebuilds the
   in-memory service.
   **Apply & restart** does that and stops + starts the container so
   the new config takes effect immediately.

   `configure` is **auto-included** for any service that declares an
   `options:` block — YAML authors don't need to add `- configure` to
   `ui.status_panels`. Services without `options:` (Python services
   that ship their own `options.py`, services with no user-tunable
   settings) don't get the panel.
4. **`log_tail`** — last N bytes of the log file.

If the YAML declares extra panels, they append after the defaults:

```yaml
ui:
  status_panels:
    - auth_token   # shown when the service has an `auth:` block
```

`auth_token` renders the current token (with copy button) when JWT mode is
off, or a "JWT enabled" badge when it's on. The framework registers
`auth_token` as a panel kind, so this Just Works if your service has
`auth:` declared.

### The Images page

Docker and compose services get a second page — **Images** — for free.
It renders one section per installable (one image for `kind: docker`,
one per entry in `images:` for `kind: compose`) with the registry tag
picker, Install / Update (pulls the chosen tag and records the
selection), Uninstall, and live pull progress. Selecting a tag makes
the service *start* with that tag: the recorded selection wins over
the YAML `tag:` / `default_tag:` at render time, the same way compose
services already resolve `$images.<name>`.

The page is generated by the framework (one shared script, one
renderer — no YAML or Python needed), so new declarative services get
it automatically. Uv services don't get it: their install axis is
Python packages, not images.

## Categories

The dashboard groups services by `category`. Pick the closest fit:

| Category | Use for |
|---|---|
| `llm` | Anything that serves LLM requests (llama-swap, OpenAI-compatible gateways like bifrost) |
| `image` | Image generation backends (comfyui) |
| `chat` | Chat frontends (sillytavern) |
| `crawler` | Web crawlers / scrapers (crawl4ai) |
| `media` | Media processing pipelines |
| `utility` | General-purpose tools that don't fit elsewhere |
| `other` | Temporary — the dashboard renders these under a less prominent heading as a nudge to update |

`OTHER` is a stopgap. If your service has a clear category, declare it.

## Worked example: bifrost from scratch

We want to add Bifrost (`maximhq/bifrost`), an LLM gateway proxy. Steps:

1. **Pick a port.** llama-swap owns 8080. Use 9090.
2. **Read the upstream docs.** Note: bind mount `-v $(pwd)/data:/app/data`,
   env vars `APP_HOST`, `APP_PORT`, `LOG_LEVEL`, `LOG_STYLE`. Web UI at `/`.
3. **Identify user-editable options.** `LOG_LEVEL` and `LOG_STYLE` — both
   should be user-editable.
4. **Write the YAML:**

```yaml
# bifrost.yaml
version: 1
kind: docker
name: bifrost
display_name: Bifrost
description: LLM gateway proxy with OpenAI-compatible API
category: llm

capabilities:
  can_generate_config: false
  can_export_for_agent: false
  can_serve_llm: true
  can_serve_image: false
  can_train_models: false
  has_web_ui: true
  can_install: true

resource_estimate:
  vram_bytes_typical: 0
  vram_bytes_min: 0
  cpu_cores_recommended: 1

image:
  repo: maximhq/bifrost
  tag: latest
  install_name: bifrost
  source_url: https://hub.docker.com/r/maximhq/bifrost

container:
  name: bifrost
  listen_host: 0.0.0.0
  listen_port: 9090
  internal_port: 9090
  health_probe_path: /
  web_ui_path: /

env:
  APP_HOST: "0.0.0.0"
  APP_PORT: "9090"
  LOG_LEVEL: "$options.log_level"
  LOG_STYLE: "$options.log_style"

volumes:
  /app/data: "$data_dir/data"

options:
  log_level:
    type: string
    default: "info"
  log_style:
    type: string
    default: "json"
```

Bifrost publishes one port, so it uses the single-port shorthand. A service
that publishes a second port declares a `ports:` block instead — see
[the two-port example](#worked-example-a-two-port-docker-service).

5. **Bootstrap-test** before merging — load the spec against a hermetic
   context and confirm it parses, validates, and constructs:

```python
from pathlib import Path
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.services import load_service_spec

ctx = service_ctx(Path("/tmp"), name="bifrost")
svc = load_service_spec(Path("genesis_worker/services/_declarative/bifrost.yaml"), ctx=ctx)
assert svc.name == "bifrost"
assert svc.config.listen_port == 9090
assert svc.image_ref == "maximhq/bifrost:latest"
```

6. **Add the spec to the test suite.** `tests/test_declarative_specs.py`
   lists built-in specs in `_BUILT_IN_SPECS`. Add the new YAML to the tuple
   so the parametrised tests pick it up. Add a spec-specific identity test
   (catches "the loader changed and broke my YAML" silently).
7. **Update the registry-all test.** `tests/test_services_registry.py`
   enumerates every service the registry constructs. Add the new name to
   the expected set.
8. **Run all four gates:** `uv run pytest -q`, `uv run pyright`,
   `uv run ruff check genesis_worker`, `uv run ruff format --check genesis_worker`.

## Worked example: a two-port docker service

A service that publishes a web UI **and** an API declares both in a
`ports:` block. The `container:` block stays — it still carries the container
name, the listen host and the health probe path — but its three port fields
go away, because the block is now the single source of truth:

```yaml
# two-port.yaml
version: 1
kind: docker
name: two-port
display_name: Two Port
description: A service with a UI and an API
category: utility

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
  cpu_cores_recommended: 1

image:
  repo: org/two-port
  tag: latest
  install_name: two-port

ports:
  - label: ui
    primary: true
    host: $options.listen_port     # the host port a client connects to
    container: 8080                # the port inside the container
  - label: api
    host: $options.api_port
    container: 8765

container:
  name: two-port
  listen_host: 0.0.0.0
  health_probe_path: /
  web_ui_path: /

options:
  listen_port:
    type: port
    default: 8080
    ui_label: Web UI port
    ui_group: Network
  api_port:
    type: port
    default: 8765
    ui_label: API port
    ui_group: Network
```

Three load-time traps the example exists to avoid:

1. **The `container:` block stays.** Only `container.listen_port`,
   `container.internal_port` and `container.extra_ports` go away — the
   container name, the listen host and the probe path are still declared
   there.
2. **The legacy port fields must go.** A spec that declares `ports:` and
   `container.listen_port` at the same time fails to load: *"declare the
   ports in one place"*.
3. **A marker host needs its `container:` port.** `host: $auto_port.api`
   without `container:` fails to load — the container port cannot default to
   a host port that is not allocated yet.

Bootstrap-test it like any other spec — the declared ports are part of the
contract:

```python
from pathlib import Path
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.services import load_service_spec

ctx = service_ctx(Path("/tmp"), name="two-port")
svc = load_service_spec(Path("genesis_worker/services/_declarative/two-port.yaml"), ctx=ctx)
assert [(p.label, p.primary) for p in svc.service_ports()] == [("ui", True), ("api", False)]
assert svc.config.listen_port == 8080 and svc.config.internal_port == 8080
assert svc.declared_host_ports() == (8080, 8765)
```

The primary becomes the runtime listen / internal port, the other port
becomes an extra published port, and both host ports are reserved against
the port allocator.

## Worked example: photoprism with user-editable config

PhotoPrism is the canonical example of a service that benefits from
ADR-036 — it has a bind mount pointing at a per-deployment photos
directory, an admin password to set, several env vars beyond the
common ones, and a port the operator might want to move. All of
this lands in the YAML via the `options:` block, surfaced through
the `configure` panel, and persisted through the same precedence
chain as everything else (ADR-036).

```yaml
# photoprism.yaml
version: 1
kind: docker
name: photoprism
display_name: PhotoPrism
description: Photo and video organizer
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

image:
  repo: photoprism/photoprism
  tag: latest
  install_name: photoprism
  source_url: https://hub.docker.com/r/photoprism/photoprism

container:
  name: photoprism
  listen_host: 0.0.0.0
  listen_port: $options.listen_port       # user-editable
  internal_port: 2342
  health_probe_path: /
  web_ui_path: /
  restart_policy: unless-stopped
  security_opts: [seccomp=unconfined, apparmor=unconfined]

env:
  PHOTOPRISM_UPLOAD_NSFW: "$options.upload_nsfw"
  PHOTOPRISM_ADMIN_PASSWORD: "$options.admin_password"

volumes:
  /photoprism/storage: "$data_dir/storage"
  /photoprism/originals: "$options.pictures_dir"   # user-editable

# No ``ui.status_panels`` entry needed; ``configure`` auto-includes
# for any service with options.

options:
  listen_port:
    type: port
    default: 2342
    ui_label: Web UI port
    ui_help: Host-side port the web UI listens on
    ui_group: Network
  pictures_dir:
    type: path
    default: "$media_vault_path"
    ui_label: Pictures directory
    ui_help: Directory PhotoPrism indexes for photos and videos (defaults to the worker's media vault at ~/media)
    ui_group: Storage
  admin_password:
    type: string
    optional: true
    ui_label: Admin password
    ui_help: Blank keeps the auto-generated one
    ui_group: Security
  upload_nsfw:
    type: bool
    default: true
    ui_label: Allow NSFW uploads
    ui_help: Toggle the PHOTOPRISM_UPLOAD_NSFW env var
    ui_group: Security
  extra_env:
    type: env_map
    ui_label: Extra environment variables
    ui_help: Additional PhotoPrism env vars (upstream docs)
    ui_group: Advanced
  extra_mounts:
    type: mount_map
    ui_label: Extra volume mounts
    ui_help: Additional host→container bind mounts
    ui_group: Advanced
```

How the user interacts with this:

1. They open the PhotoPrism status page and click the **Configure**
   button. A modal dialog opens with one widget per option,
   grouped by `ui_group` (Network / Storage / Security / Advanced).
2. They edit `pictures_dir` to `/srv/photos` and click **Apply**.
3. The dialog writes the form's values — every rendered option,
   `pictures_dir` among them — to
   `<config_dir>/services/photoprism.overrides.json` and rebuilds the
   in-memory service. The dialog closes; the running container still
   uses the old bind mount until restart.
4. They open the dialog again and click **Apply & restart**, or
   stop/start the service manually on its status page. The
   container starts with the new bind mount.

The two map options (`extra_env`, `extra_mounts`) are edited as free-form
text, one mapping per line, instead of scalar fields (ADR-059):

- `extra_env` — one `KEY=VALUE` per line.
- `extra_mounts` — one `<container path>=<host path>` per line. The
  container path comes first, matching the direction of the map
  everywhere else (`volumes:` in the YAML, the `dict[str, Path]` option
  type).

Blank lines and `#` comments are ignored, a line without `=` is ignored,
whitespace around both sides is stripped, and matching quotes around the
value are stripped. The panel shows how many entries it parsed, so a
dropped line is visible.

Every option lands in the same file,
`<config_dir>/services/photoprism.overrides.json`. The merge order
inside `Settings.options_for` is flat-file-first, sidecar-second, so the
sidecar wins on key collisions (the typed knob is the discovery
surface; the map is the long tail — a user who types
`PHOTOPRISM_UPLOAD_NSFW=false` into `extra_env` while the typed knob
is `true` gets the long-tail value).

For a **compose** service the map travels to the container through the
framework-managed env file the spec declares (`env_file:`) — the compose
kind's typed knobs live in the template's `environment:` block and win
there. See
[the compose tutorial](declarative-compose-services.md#the-environment-the-users-extra_env-reaches-the-container).

## Limitations (when to fall back to Python)

YAML can't express:

- **Post-install file patches** (cptr's `patch_pi_timeout`). The hooks
  system gives you a registry of pre-start actions, but they're declarative
  too — if you need Python to manipulate a file, write a Python plugin.
- **Custom installables.** The built-in installable types are
  `DockerImageInstall` (docker pull + 15-min registry cache) and
  `UvToolInstall` (uv tool install + PyPI lookup). Anything else needs
  Python.
- **Multi-process services** that need orchestration across several
  containers / processes. Declarative services are one container or one
  binary.
- **Lifecycle that doesn't fit start/stop/status** — anything requiring a
  third state (e.g. "migrating") or a custom restart sequence.

If your service hits any of these, drop into Python — but write the YAML
*first* to clarify what the framework already gives you, then add only the
minimum Python the YAML can't express.
