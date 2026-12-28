# ADR-060: Inference engines are modules — an engine registry for the llama-swap service

## Title

Inference engines are plugins: an engine-module registry keyed by engine type
(llama-server, radiance, …), with the engine choice resolved by a pure
cascade over model kind, hardware and user preference. llama-server runs as
the official `ghcr.io/ggml-org/llama.cpp` container image — the first
non-radiance member of the family.

## Status

Accepted (2026-12-27, at the plan gate, with one revision: the service-level
engine choice is per model kind, not global). This replaces the round-1 draft
of this ADR (rejected at the plan gate on 2026-12-27; never committed, never
accepted). The plan is
[`docs/arch/plans/plan-062-llama-swap-engine-registry.md`](../plans/plan-062-llama-swap-engine-registry.md).

This ADR also amends ADR-042 §8, which listed "a docker image as the
service's engine" as out of scope ("a docker record has no host binary, so it
can be installed and listed but not selected as the llama-server binary the
config generator points at"). That exclusion is withdrawn: a docker record may
now be the engine, and the deployment (host binary vs container) follows from
the kind of the record the engine resolves to.

## Context

### The service was designed for exactly one engine shape

The llama-swap service was designed in a world with exactly one inference
engine shape: a GGUF model served by a llama-server binary, and exactly three
binaries — CPU, Vulkan and CUDA — differentiated only by which GPU they
target. The whole resolution system was built around one question:

> given the hardware (GPU vendor + which GPU index) and the user's override,
> which of the three llama-server binaries do we run?

That question had one answer, it was system-wide, and "the engine" was always
a binary path. Hardware detection (NVIDIA → CUDA, AMD → Vulkan, else CPU)
plus a device-index pin was sufficient.

Two things changed at once.

1. **The deployment of the engine is no longer always a binary.** Radiance
   runs as a container (ADR-044). llama-server now runs as a container too —
   the official upstream image, which removes our CUDA build pipeline and its
   licensing exposure. A container engine cannot be expressed as "the path to
   a binary".
2. **The set of engines is no longer fixed at three.** We are moving toward
   many inference servers, each potentially a container, each tied to a
   hardware capability (AMD-specific, NVIDIA-specific, Vulkan-cross,
   CPU-fallback) and each tied to a model kind (GGUF, radiance `.rad`, more
   later).

The current design — llama-server-first, radiance bolted on as a completely
separate code path — does not scale to "many inference servers equally".

### The reduction that no longer fits

Today the resolution layer reduces everything to one string. A record
(`github_release` or `docker_image`), its installable, its variant key, its
backend hint, the device pin and the install state collapse into
`BuildOptions.default_binary` — a single binary path — plus a
`binary_variant` backend string. Everything else is discarded on the way.

That reduction is why the layer grew the shape it has:

- `variant_keys()`, `_record_for_variant()` and the variant-uniqueness check
  in `set_installable_records()` all filter on
  `record.kind == "github_release"`, because only a GitHub release has a
  `binary_path()`. A docker record can be installed and listed but cannot be
  selected as the engine (ADR-042 §8).
- The engine-specific vocabulary sits in the *core* rather than in the
  engine: `generate_config.py` knows that `kv_cache` means `-ctk`/`-ctv` and
  that its values are `q8_0`/`q4_0`; `options.py` knows that radiance's
  `kv_cache_dtype` is `bf16|i8|i6r|i4r|fp8`.
- The recipe schema has a flat block of llama-server fields plus a nested
  `radiance:` block, and the config editor has a hand-written form per
  engine.

### The records/installables layer has six smells

They are named here because the rewrite must not reintroduce them.

1. **The double merge.** `LlamaSwapService.__init__` calls
   `merge_records(seeds, user_records)` and throws the result away;
   `set_installable_records()` merges again.
2. **The defensive restore.** `__init__` catches the validation error and
   recomputes `merge_records(self._seeds, [])` plus `_rebuild_installables()`
   to "restore" state that `set_installable_records()` never disturbed — all
   its validation is front-loaded before the first mutation, so there is
   nothing to restore.
3. **Validation and mutation in one method.** `set_installable_records()`
   validates and assigns in the same body, so a caller cannot tell whether a
   failure left the state clean.
4. **Two ways to sync `_installables` with `_records`.**
   `set_installable_records()` assigns installables directly from the merged
   list; `_rebuild_installables()` re-derives them from the current records.
5. **The hardcoded `github_release` filter** in the engine-resolution path
   (smell 5 above).
6. **The lossy reduction** to a single binary-path string.

### The upstream facts that make the container deployment sane

Read from the upstream repository, not from memory:

- `docs/docker.md` lists the `server` image family: `server` (CPU),
  `server-cuda` (CUDA 12), `server-cuda13` (CUDA 13), `server-vulkan`. The
  registry also publishes build-pinned tags (`server-cuda-b4740`, …).
- The `server` target's entrypoint is `/app/llama-server`; the image sets
  `LLAMA_ARG_HOST=0.0.0.0`, `LLAMA_ARG_PORT=8080` and declares
  `HEALTHCHECK curl -f http://localhost:8080/health`. It runs as **root**, so
  a bind-mounted model file is readable whatever its host mode.
- All three images build with `-DGGML_BACKEND_DL=ON -DGGML_CPU_ALL_VARIANTS=ON
  -DGGML_NATIVE=OFF`: the image ships one CPU backend per feature level and
  picks the best at runtime, so the portable build is **not** slower than a
  native build.
- Every llama-server flag the generator emits exists upstream
  (`--kv-unified`, `--jinja`, `-fa`, `--ctx-checkpoints`, `--cache-ram`,
  `--fit-ctx`, `--no-mmproj-offload`, `--spec-type`, `--model-draft`,
  `--chat-template-file`, `--chat-template-kwargs`, `--reasoning-budget`,
  `--parallel`). Nothing depends on our fork.
- llama-swap itself documents the container pattern in its
  `config.example.yaml` — including `ghcr.io/ggml-org/llama.cpp:server` —
  and requires `cmdStop: docker stop ${MODEL_ID}` so an unload stops the
  container rather than the `docker run` client.

Our CUDA binary came from `genesis-scaffolding/llama.cpp-cuda`, a fork that
exists only because upstream does not publish CUDA binaries, and whose GitHub
Action rebuilds them on every upstream push. That pipeline is fragile, slow,
and it repackages NVIDIA's proprietary redistributable under our own
organisation's name.

## Decision

We will make inference engines a **module registry** inside the llama-swap
service plugin, give every installable record a second discriminator (the
engine type), and resolve the engine per model with a **pure cascade**.
llama-server becomes a container engine; radiance becomes one member of the
same family; the llama-swap proxy stays exactly what it is.

### 1. Two independent discriminators on a record

A record carries two discriminators that do not know about each other:

| discriminator | values | drives |
|---|---|---|
| `kind` (acquisition) | `github_release`, `docker_image` | the **factory**: how the artefact is fetched and installed |
| `engine` (engine type) | `llama-server`, `radiance`, … | the **registry**: how the artefact is run once acquired |

They compose. A record says "acquire via `docker_image`, run as the
`llama-server` engine". The acquisition layer keeps its kind-agnosticism
(ADR-042); the engine axis is new and orthogonal.

`utils/installables/records.py` gains one field on `InstallableBase`:

```python
engine: str | None = None   # the engine type; None = not an engine (e.g. the proxy)
```

The `llama-swap` proxy record keeps `engine: None` — it is the primary
installable and not an engine option. `variant` and `backend` keep their
names and their meanings (the selection key and the accelerator affinity), so
the per-node sidecars written by earlier versions keep working.

The YAML declares both:

```yaml
- kind: docker_image
  name: llama-server-cuda
  label: llama-server (CUDA, official image)
  engine: llama-server
  variant: cuda
  backend: cuda
  image: ghcr.io/ggml-org/llama.cpp
  tag_pattern: "server-cuda*"
  default_tag: server-cuda
```

### 2. The engine module interface

Each engine type owns a module in `services/llama_swap/engines/`. The module
owns everything engine-specific:

```python
class EngineModule(ABC):
    engine_type: ClassVar[str]                  # "llama-server"
    model_kinds: ClassVar[tuple[str, ...]]      # ("gguf",) — the model kinds it serves

    # --- identity: what does this option run? ---
    def resolve_identity(self, record, installable) -> EngineIdentity | None: ...

    # --- command: how is the llama-swap entry rendered? ---
    def render(self, request: EngineRenderRequest) -> EngineCommand: ...

    # --- knobs: what does this engine accept, and in which vocabulary? ---
    def knob_spec(self) -> EngineKnobSpec: ...
    def computed_knobs(self, request) -> Mapping[str, Any]: ...

    # --- agent export: what does the pi exporter need to know? ---
    def agent_export(self, request) -> AgentModelInfo: ...
```

* **Identity.** `EngineIdentity` says what the option runs: a `deployment`
  (`BINARY` or `CONTAINER`), a `ref` (a binary path or an image ref) and the
  installed `version`. The base implementation derives it from the record's
  acquisition kind — a `docker_image` record is an image, a `github_release`
  record is a binary — and returns `None` when the option is not installed.
  A module that has no binary form (radiance) narrows it.
* **Command.** `EngineCommand` carries the llama-swap entry parts the engine
  owns: `cmd`, `cmd_stop`, `check_endpoint`, `proxy`, `env`, `ttl`,
  `unload_timeout_s`, the sidecar files to write next to `config.yaml`, and
  any warnings. The module owns the port/host handling, the device env
  handling and the mount planning, because those are engine-specific.
* **Knobs.** The module declares its knobs — name, kind, vocabulary, help,
  bounds, whether the knob is service-level and whether it is overridable
  per model — and how each resolved value becomes part of the command.
  Radiance declares `kv_cache_dtype` over `bf16|i8|i6r|i4r|fp8` with a hint
  per value; llama-server declares `kv_cache` over `q8_0|q4_0`, the ctx/spec/
  sampling knobs, and the `binary` escape hatch. **The core never mentions
  either vocabulary; it asks the module.**
* **Agent export.** The pi exporter needs a context window, whether the model
  has a vision tower, and a reasoning vocabulary. Those are engine
  properties, so the module answers them instead of the exporter reading
  llama-server-shaped fields off the evaluated config.

### 3. The registry

`services/llama_swap/engines/__init__.py` owns the registry. It discovers the
modules in the package (`pkgutil.iter_modules`), registers each one, and
exposes:

```python
def engine_module(engine_type: str) -> EngineModule: ...   # raises UnknownEngineType
def known_engine_types() -> tuple[str, ...]: ...
```

Adding an engine is: write the module (identity + rendering + knobs), drop it
in `engines/`, and add a YAML record declaring the engine type and where to
download it. **No core logic changes.**

The core delegates at four points: identity resolution (the service, when it
builds the engine options), the selection (the pure cascade, over the option
list), the knob resolution and the rendering (the generator, per model), and
the agent export (the pi exporter).

### 4. The engine-option family

A record with an `engine` is an **engine option**. The service resolves the
enabled ones into a list of plain values:

```python
@dataclass(frozen=True)
class EngineOption:
    name: str                    # the installable name
    engine_type: str             # "llama-server" | "radiance"
    key: str | None              # the selection key (the record's `variant`)
    backend: str | None          # the accelerator affinity
    model_kinds: tuple[str, ...]
    identity: EngineIdentity | None   # None = not installed
    order: int                   # the declaration order, the final tie-break
```

This is the structured value that replaces the lossy `default_binary` string
(smell 6). The core passes it around; only the module interprets it.

### 5. The generalised cascade — a pure function

The engine choice for a model becomes:

```
user per-model override
  → what the recipe suggests
    → the default engine for this kind of model + this hardware
```

It is implemented as a **pure function** with no I/O, no globals and no
service access, so it can be unit-tested in isolation:

```python
def select_engine_option(
    *,
    model_kind: str,
    options: Sequence[EngineOption],
    device: ComputeDevice | None,
    override_key: str | None,      # the per-model user choice
    recipe_type: str | None,       # the recipe's engine tag
    service_keys: Mapping[str, str],  # the service-level choice, per model kind
) -> EngineSelection: ...
```

The rules:

1. **Eligible** = the options whose `model_kinds` contain the model's kind.
2. **The per-model override wins.** If it names an eligible option, that is
   the selection. An override that names an unknown or ineligible option is
   an error, reported with the reason.
3. **The recipe's engine tag narrows the candidates** to the options of that
   engine type. The service-level choice **for that model kind** then picks
   among them when it names one of them.
4. **The automatic pick** ranks the remaining candidates by *affinity* to the
   effective device first (the option whose backend matches the device's
   preferred backend wins), then by *installed* state, then by declaration
   order. The affinity table is the accelerator's, not the engine's:
   `cuda → nvidia`, `vulkan → amd, intel`, `rocm → amd`, `cpu → any`.
   When no candidate matches the device, the selection is an error naming the
   option to install.
5. An explicit choice is honoured even when it does not match the device's
   affinity; the selection carries a warning.

The service-level choice is **per model kind**: the service option slice
maps a model kind to the selection key the operator wants for that kind
("for GGUF models I want llama-server"), and the Status page offers one
dropdown per model kind. The planner had recommended one global key; Gen
decided for the per-kind shape at the plan gate.

The result records *where* the choice came from (`override`, `recipe`,
`service`, `default`), so the config editor and the status page can say why.

### 6. The knobs move into the modules

The recipe's llama-server fields and its nested `radiance:` block become one
engine-agnostic payload:

```yaml
gemma4:
  match: "gemma4"
  engine: llama-server
  knobs:
    sampling: {temp: 1.0, top_p: 0.95, top_k: 64}
    chat_template_file: gemma-4-chat-template.jinja
    spec: {type: draft-mtp, n_max: 2}
```

`Recipe` keeps `match`, `engine` (the engine type) and `knobs: dict[str, Any]`.
The module validates the payload against its own vocabulary; the core never
sees a dtype name. The knob cascade is generic — `override > recipe >
default recipe > service > computed` — with the *computed* layer produced by
the module (llama-server's size-based `kv_cache` and `mmproj_offload`
fallbacks).

The per-model override file keeps its free-form shape; its keys are knob
names, validated against the selected module.

### 7. The records/installables layer is rewritten

The six smells are resolved by one small store with an explicit shape:

* **One merge.** The merge happens in one place, on the commit path.
* **No restore.** A failed validation leaves the committed state untouched,
  because validation is front-loaded and pure. The constructor starts from
  the seeds, attempts the user's records, and on failure keeps the seeds and
  records the error for the Binaries page.
* **Validate, then commit.** `validate_records()` is pure and raises before
  any mutation; the commit assigns the records and the installables once.
* **One sync chokepoint.** A single `_sync()` derives the installables from
  the records. There is no second derivation path.
* **Kind-agnostic.** The engine-resolution path never filters on the
  acquisition kind. Only the factory does. The validation checks that the
  engine type is known to the registry and that the module accepts the
  record's acquisition kind.
* **No lossy reduction.** The engine options are structured values.

### 8. llama-server as a container engine

The three llama-server records become `docker_image` records of
`ghcr.io/ggml-org/llama.cpp` (CUDA 12 by default, `server-cuda13` offered on
the same record, CPU and Vulkan likewise). The `llama-server` module renders
both deployments:

* **binary** — today's command, byte-identical: `<path> --model <host path>
  … --port ${PORT} --host 127.0.0.1`.
* **container** — a `docker run` of the image: the model, mmproj, draft and
  chat-template files bind-mounted read-only at fixed container paths, the
  published port bound to `127.0.0.1` and mapped to the container's fixed
  port, the device env passed with `-e` (llama-swap's `models.*.env` would
  land on the `docker` *client*), the GPU arguments chosen from the host
  snapshot, and `--port`/`--host` replaced by the container's own.

The record's `binary` knob (the Prism fork escape hatch) keeps working: an
explicit binary path renders that model as a binary entry, in a config file
that also holds container entries.

### 9. Radiance is a member of the family

Radiance keeps its container, its knobs, its vocabulary and its YAML config
file. What changes is where it lives: `engines/radiance.py` implements the
module interface, its knobs move into its own spec, and it is selected by the
same cascade as every other engine — by model kind (`.rad`) and hardware
affinity (AMD). It is no longer a special code path beside llama-server.

### 10. The llama-swap proxy is untouched

The `llama-swap` record stays the `primary: true` installable, acquired from
`mostlygeek/llama-swap` as a GitHub release, with no engine type. It is not
an engine option and never enters the cascade.

## Consequences

**Positive**

- Adding an inference server is a module and a YAML record. The core does not
  change, and neither does the resolution layer's shape.
- The engine choice is a pure function with a table-driven test, instead of a
  chain of `if record.kind == "github_release"` filters spread across the
  service.
- The records layer has one merge, one sync and one validation path. A
  malformed user record cannot leave the service in a half-applied state.
- The engine vocabulary lives next to the engine that owns it. Radiance's
  dtypes and llama-server's quant flags are declared, not hardcoded in the
  generator, and the config editor's per-engine forms become one generic
  form driven by the module's knob spec.
- The CUDA build pipeline and the `genesis-scaffolding/llama.cpp-cuda` fork
  stop being a dependency of the backend: the engine comes from the upstream
  project's own CI, on the upstream project's own licence terms.
- A node gets a new engine by pulling an image: seconds, not a CUDA build.

**Negative**

- The change is much larger than "swap binaries for images". The recipe
  schema, the service option shape, the override forms and the config editor
  all move, and `recipes.yaml` is migrated.
- The generic knob form replaces two hand-written forms. The UI is simpler
  in code and slightly less hand-tuned.
- The engine option's `deployment` is derived from the acquisition kind, so
  an engine type cannot be acquired one way and run another. A third
  discriminator would be needed for that; we do not have a use case yet.
- The published model port must be bound to `127.0.0.1` in the container
  deployment. The radiance renderer publishes on `0.0.0.0`; that should be
  narrowed too.
- Sharded GGUFs are now served, as one entry per variant. Before the
  shard-family follow-up they were not: the catalog emitted one entry per
  shard, and neither deployment could load a split model.
- The registry's tag list is paginated at 100 per page and the current
  client reads one page.

**Neutral**

- The record field names (`variant`, `backend`) are unchanged, so the
  per-node sidecars written by earlier versions keep working, and an operator
  who overrode `llama-server-cuda` keeps their `github_release` record until
  they delete the override.
- The `github_release` installable kind stays in the schema and the factory.
- The `llama-swap` proxy stays a host binary and stays primary.
- The image is pulled by the worker's install path, not at model start, so
  the first start after a fresh install does not pay the pull — unless the
  tag has moved since.
- The container's filesystem is ephemeral: the prompt cache is lost when the
  container is replaced, exactly as it is lost when the binary restarts.

## Plan

`docs/arch/plans/plan-062-llama-swap-engine-registry.md` — the file-by-file
implementation plan: the engine package and the registry, the record schema,
the pure cascade, the records-layer rewrite, the knob machinery, the
llama-server container member, the radiance migration, the UI, the tests, and
the toolkit-side prerequisite.

## Amendments

**Phase 4 (the knob machinery) sharpened four points of §6.**

- The knob kinds gain `path`: a knob whose value names a host path (the
  llama-server binary) is resolved against the checkout root. The engine
  owns the knob; the core resolves the path.
- The cascade keeps its five layers, but a knob may declare that it does
  not cascade to the default recipe. The knobs whose value is replaced
  wholesale (the sampling dict) and the artefact knob do not: the
  default recipe does not pin a binary (spec-007), and the engine's own
  artefact outranks it.
- A module declares whether it takes the model's device pin. The
  llama-server does (it pins the device through its env); an engine whose
  container picks its own GPU does not, so the host's accelerator does not
  gate its selection.
- The evaluated config carries the resolved knob map and its provenance,
  not one field per engine. The config editor renders the effective
  configuration from the module's spec, and the pi exporter reads the
  module's `agent_export()`.

**Phase 6 (the UI) settled three points of §5.**

- The service-level choice is written per model kind: the option slice
  `service_engine_keys` maps a kind to the wanted selection key, and the
  Status page offers one dropdown per kind. For the GGUF kind the legacy
  `llama_server_variant` setting *is* that kind's choice; the write path
  keeps the two in step, so they cannot disagree about which option
  serves the GGUF models.
- The dropdown lists the options that carry a selection key — an option
  without one cannot be named — and "auto". Each entry reads: the key, the
  engine type, the deployment and the accelerator the option wants. The
  deployment is derived from the record's acquisition kind, so it is known
  even when the artefact is not installed; the install state is shown on
  the resolved line below the dropdown, not in the entry, so the entry
  stays stable when the operator pulls or uninstalls an image.
- The pre-registry path — the operator's own hand-built llama-server — is
  no longer a dropdown entry. It stays reachable through the option slice
  and the environment; when it is active the Status page says so, and the
  operator leaves it by choosing an option (or "auto").

**The shard-family follow-up (a model is one entry per variant).**

The registry rewrote the engine resolution but carried the catalog's
one-entry-per-shard shape into the config: a split GGUF became N entries,
each naming one shard, and neither deployment could load it. The container
mounted one shard and pointed `-m` at it; the binary path pointed `--model`
at a blob whose name is a sha256. llama.cpp finds a split model's siblings
by name, beside the file it is given, so both paths failed at model load.

The rule now: **a model is one entry per variant, not per file.** The
weight files of one variant group into a *family*, keyed by the stem (the
file name minus the `-NNNNN-of-NNNNN.gguf` suffix) and the declared shard
count. The family is the unit the whole pipeline speaks in:

- The generator emits one entry per family. The entry id and the display
  name come from the stem, so a variant reads as its variant, not as one
  of its shards.
- The container mounts every shard of the family side by side under their
  catalog names, and loads the first one.
- The binary deployment has no mounts to lean on, so the generator
  materialises a directory of links per family beside the config and points
  `--model` at the first shard inside it. (`--shard` would be one flag
  instead of a directory, but the host builds this node runs do not have
  it.)
- The projector and the draft belong to a family, not to a shard: a
  projector in the family's own directory serves it, otherwise the
  repo-root projector serves every family; a draft serves the family whose
  quantisation it names, and no draft is attached when the match is not
  unambiguous.
- A per-model override keyed on the old per-shard id still reaches the
  family; the id it was written under is a legacy key.

Two consequences the operator sees: the entry ids of sharded models change
(one id per model instead of one per shard), and the pi export lists the
model once. The single-file models are unchanged, byte for byte.

**The design review of 2026-12-28 (the selected option is the source of truth).**

The cascade picked the *module* from the recipe's engine tag and the
*option* from the cascade. Two places chose the engine, and they could
disagree: with two engines serving one kind, the module that rendered the
model was not the module of the option that ran it — llama-server's module
rendered llamacpp2's image with llama-server's flags — and a recipe that
named no engine had no module at all when the kind had two engines, so
every model falling through to the bundled `default` recipe was dropped
from `config.yaml`.

Two rules now hold, and they close the gap between the engine that runs a
model and the engine that renders it:

- **The module follows the selected option.** The generator asks the
  registry for the module of `selection.option.engine_type`. The recipe's
  engine tag is no longer the thing that selects the rendering module; it
  stays the *match filter* (which recipes apply to a model) and the
  *knob-validation target* (a tagged recipe's knobs are validated against
  its engine's spec). The legacy path — no engine option serves the model
  — falls back to the kind's engine, as before.
- **The recipe's engine tag narrows the candidates.** A service-level
  choice that names an option of another engine is set aside, and the
  recipe's engine wins. The set-aside is reported: the warning names
  the recipe, the engine tag it targets and the choice that was set
  aside. The service-level choice was dropped silently before; under a
  second engine for one kind that is the common case. The per-model
  override was set aside the same way; the amendment below changes
  that.

The single-file, single-engine case is unchanged, byte for byte: with one
engine per kind, the option's engine type is the recipe's tag (or the
kind's only engine), so the same module renders the same command.

**The design review of 2026-12-28, part two (one engine per family, and the
last kind⇒engine leaks).**

The first part of the review made the module follow the selected option. It
left five questions open. They are settled here.

**One entry per family (M2).** A family — one set of weight files — is one
entry in `config.yaml`, so it is served by one engine. Two recipes naming
the same family on two engines no longer produce two entries for the same
weights; the resolver keeps one engine's worth of them:

- Recipes naming the **same** engine are siblings — different use-case
  variants of one family on one engine, like the bundled `qwen3.6-thinking`
  and `qwen3.6-instruct` — and all of them serve the family. Two entries,
  as before.
- Recipes naming **different** engines compete. The most specific match
  wins (the longest keyword, as in the shadowing rule); a recipe that names
  an engine beats one that names none; a tie goes to the engine the cascade
  would pick for that kind — the operator's per-kind choice, else the
  hardware affinity — and finally to the order the recipes are declared in.
  The recipes that lose are set aside, and the set-aside is reported.

The engine of the entry is the cascade's answer, in the cascade's order: the
per-model override, then the recipe's engine tag narrowing, then the
service-level choice for the kind, then the hardware affinity. The recipe's
engine tag is a narrowing hint, not a lock.

**The contradiction is loud (M3).** When the recipe's engine tag and the
selected engine disagree — a per-model override naming another engine's
option — the override wins: it is the operator's explicit choice for that
model. The recipe's knobs belong to the engine that was not selected, so
they are dropped, and the clash is reported: the warning names the recipe,
its engine tag, the engine that was selected and the knobs that were
dropped. Before this, the recipe's engine tag narrowed the candidates
*before* the override was looked up, so the override was set aside and the
conflict could not arise.

**The kind vocabulary is closed (M5).** `ModelKind` is a fixed two-member
enum (`GGUF`, `RAD`) and `model_kind_for_file` is the fixed extension→kind
mapping. The registry treats kinds as open strings — a module may declare
`model_kinds=("gguf", "awq")` — but nothing in the core can produce a kind
outside the enum. Adding a kind (safetensors, say) is a **core change**:
edit `ModelKind` and `model_kind_for_file` by hand. It is not a registry or
plugin action, and this ADR does not open the enum.

**The knob spec is per engine, not per (engine, kind) (M7).** An engine
declares one knob vocabulary — `EngineModule.knob_spec()` — and that
vocabulary serves every kind the engine serves. Today each engine serves
exactly one kind, so one spec is unambiguous. If an engine ever serves two
kinds with different dialects, the spec has to gain a kind dimension: a
change to the module interface, not a knob-naming convention. It is not
built here.

**The last kind⇒engine leaks (M6).** Five places used a model kind as a
synonym for an engine. They ask the engine now:

| place | before | now |
|---|---|---|
| `ui/status.py` | `_KIND_NAMES = {"gguf": "GGUF", "rad": "radiance"}` — a kind→engine-name table | the engine module names the kind it serves (`EngineModule.kind_label`) |
| `service.py` `_generation_engine_options` | the legacy path dropped every option whose kinds contain `gguf` | the legacy path drops the legacy engine's options (`llama-server`), not a kind's |
| `service.py` `_service_engine_keys`, `set_service_engine_key` | the legacy variant was wired into the GGUF kind's slot | the legacy variant is the legacy engine's choice: it stands for the kinds that engine serves |
| `service.py` `engine_install_hint` | "add an engine option for GGUF models" | the message names the engine |
| `ui/config_editor.py` | `if cfg.model_kind == ModelKind.RAD:` — the radiance branch | the engine module names the container path of the model (`EngineModule.container_model_path`) |

The single-engine case is unchanged: one engine serves one kind, so the
engine's own answer is the kind's answer.
