# Plan (round 2) — An engine-module registry for llama-swap, with llama-server as a container engine

**Task:** `t-s91mha-llama-cpp-docker` — "Run llama.cpp (llama-server) as Docker images instead of binaries (CUDA, Vulkan, CPU)".
**Worktree:** `/home/gentran/Documents/worktrees/t-s91mha-llama-cpp-docker/genesis-agent-backend` (branch `se/t-s91mha-llama-cpp-docker`; `git fetch origin && git merge origin/main` → *Already up to date*, no conflicts).
**Status:** plan only. Nothing implemented, nothing committed.
**ADR:** `docs/arch/adr-060-llama-swap-engine-registry.md` (written, untracked — it replaces the round-1 draft, which was rejected at the plan gate and never committed).
**Round-1 plan:** `/tmp/se-t-s91mha-plan.md` (superseded by this document).

---

## 0. What changed since round 1, and how this plan answers it

Round 1's approach was "mirror radiance's shape for llama-server, keep the existing resolution layer". That was rejected: it reaches the wrong architecture. This plan makes **the family the deliverable** and llama-server-as-container the first non-radiance member.

| # | Gen's direction (round-1 feedback) | Where it is answered |
|---|---|---|
| 1 | **The engine-module registry**: a module per engine type owning command rendering, knobs/vocabulary, identity resolution; a registry keyed by engine type; the core loads and delegates. | §2.1 (the interface), §2.2 (the registry), §2.6 (the rendering contract), §3 (the delegation map) |
| 2 | **Two independent discriminators on a record**: acquisition `kind` drives the factory; engine type drives the registry; they compose. | §2.3 (the schema), §6 (the YAML) |
| 3 | **The generalised cascade as a pure, unit-testable function**: model kind + hardware + user choices → selected engine option. | §2.5 (the function), §2.4 (the option family), §8.2 (the table test) |
| 4 | **llama-server as a container engine**: the three records flip to `docker_image`; the module renders a `docker run`; radiance becomes one member of the family, not a special path. | §4 (llama-server), §5 (radiance) |
| 5 | **A clean rewrite of the records/installables layer**, resolving the six named smells — do not preserve them. | §2.7 (the store), §6 (the file-by-file) |
| 6 | **The llama-swap proxy untouched as the primary installable.** | §5.3, §6 (the seed file) |

### 0.1 Clarifications and one point of disagreement — stated, not dropped

Nothing in the feedback is rejected. Four points need sharpening, and one needs a decision that Gen has not made:

1. **The deployment is derived, not declared.** The feedback describes the module as owning "the `cmd` (binary invocation or `docker run`)", so one engine type covers both deployments. The deployment itself is then a property of the *acquisition kind*: a `docker_image` record is a container, a `github_release` record is a host binary. We do **not** add a third discriminator for it — a module may still *restrict* the kinds it accepts (radiance accepts no binary form), but it cannot acquire one way and run another. *Recommendation: keep the two discriminators and derive the deployment.* A third field is one more thing to get wrong in a hand-edited YAML, and there is no use case for it today.
2. **The cascade needs the install state as an input.** "Pure" means no I/O and no service access; it does not mean blind. Each candidate option carries whether it is installed, so the function can distinguish *not eligible* from *eligible but not installed*. The install state is collected by the service (which owns the installables) and passed in as data.
3. **The selection key keeps the name `variant`.** The feedback does not ask to rename it, and renaming it would invalidate every per-node sidecar written by earlier versions. The record keeps `variant` (the selection key) and `backend` (the accelerator affinity) and gains `engine` (the engine type). *Open point 3 in §10.*
4. **The recipe's `engine` tag changes meaning**, from "the model kind this recipe is for" to "the engine type this recipe configures". The bundled `recipes.yaml` writes `engine: llama_server` in ~20 places; the migration is `llama_server → llama-server`. The tag still gates which models a recipe applies to, because a module declares which model kinds it serves. *This is a mechanical data migration, listed in §6.*
5. **The service-level choice is per model kind.** The feedback's cascade has three levels (per-model override → recipe → default for kind+hardware). The service-level "which engine do I want on this box" setting has to live somewhere, and the feedback does not say where. This plan puts it **inside the bottom level** as a *preference among the candidates the recipe narrowed*, not as a level of its own. **Gen's decision at the plan gate (2026-12-27): the choice is per model kind, not global** — "for GGUF models I want llama-server", "for radiance models I want radiance". The option slice maps a model kind to the wanted selection key, and the Status page offers one dropdown per model kind. *Open point 1 in §10.*

---

## 1. Goal

The llama-swap service serves every LLM in the fleet through one engine. Today that engine is a host binary, and the whole resolution layer was built to answer one question: *given the hardware and the user's override, which of the three llama-server binaries do we run?*

Two things have changed: the engine's **deployment** is no longer always a binary (radiance is a container; llama-server becomes one), and the **set of engines** is no longer fixed at three (more inference servers are coming, each tied to a hardware capability and a model kind).

So the deliverable is the **engine-option family**: a registry of engine modules, a record schema that can declare any engine type, and a pure cascade that picks the engine for each model. The original ask — run llama-server as the official Docker images — is satisfied as the first non-radiance member of that family.

Out of scope: the llama-swap proxy stays a host binary; ROCm/MUSA/SYCL llama.cpp variants are not adopted; sharded GGUFs stay broken (pre-existing, §11 risk 10 — closed by the shard-family follow-up on 2026-12-28).

---

## 2. The target architecture

```
genesis_worker/services/llama_swap/
  engines/
    __init__.py        the registry: discovery, register, engine_module(), known_engine_types()
    base.py            ModelKind, Deployment, EngineIdentity, EngineOption, EngineCommand,
                       SidecarFile, EngineRenderRequest, AgentModelInfo, EngineModule (ABC)
    knobs.py           EngineKnob, EngineKnobSpec, the validation, the layer resolver
    selection.py       select_engine_option()  — the PURE cascade
    llama_server.py    the llama-server module (binary + container deployments)
    radiance.py        the radiance module (container only)        [moved from ../radiance.py]
  record_store.py      the rewritten records/installables layer      [new]
  generate_config.py   the pipeline; the core delegates to the modules
  service.py           the engine-option family; the record store's caller
  options.py           the service's own options; the engine slices live in ctx.options["engines"]
  recipes.py           Recipe.knobs: dict[str, Any]  (the engine-agnostic payload)
  overrides.py         unchanged (a free-form dict per entry; the keys are knob names)
  ui/                  the generic knob form; the engine dropdown; the engine-type field
```

### 2.1 The engine module interface

`engines/base.py`:

```python
class EngineModule(ABC):
    """Everything engine-specific about one inference engine type."""

    engine_type: ClassVar[str]                 # "llama-server"
    model_kinds: ClassVar[tuple[str, ...]]     # ("gguf",) — the model kinds it serves

    # --- identity: what does this option run? ---
    def resolve_identity(self, record: InstallableRecord,
                         installable: ServiceInstall | None) -> EngineIdentity | None:
        """The artefact this option runs, or None when it is not installed.

        The default derives it from the acquisition kind: a docker_image
        record is an image, a github_release record is a binary. A module
        with no binary form narrows this.
        """

    # --- command: how is the llama-swap entry rendered? ---
    @abstractmethod
    def render(self, request: EngineRenderRequest) -> EngineCommand: ...

    # --- knobs: what does this engine accept, and in which vocabulary? ---
    @abstractmethod
    def knob_spec(self) -> EngineKnobSpec: ...

    def computed_knobs(self, request: EngineRenderRequest) -> Mapping[str, Any]:
        """The size-based fallback layer (llama-server's kv_cache / mmproj_offload)."""

    # --- agent export: what does the pi exporter need to know? ---
    def agent_export(self, request: EngineRenderRequest) -> AgentModelInfo: ...
```

The four responsibilities map one-to-one onto the feedback's three bullets plus the export:

* **Command rendering** — `render()` returns the whole llama-swap entry: the `cmd`, the `cmdStop`, the `checkEndpoint`, the `proxy`, the port/host handling, the device env handling, the mount planning, the TTL and the unload timeout. The core does not know how any of that is done.
* **Knobs and vocabulary** — `knob_spec()` declares the knobs: name, kind, vocabulary, per-value hints, bounds, whether the knob is service-level, whether it is overridable per model, the help text. Radiance declares `kv_cache_dtype` over `bf16|i8|i6r|i4r|fp8` with a hint per value; llama-server declares `kv_cache` over `q8_0|q4_0`, the ctx/spec/sampling knobs, and the `binary` escape hatch. **The core never names a dtype or a quant flag.**
* **Identity resolution** — `resolve_identity()` answers "what does this record run, and is it installed?" for the module's kind.
* **Agent export** — the pi exporter needs a context window, a vision flag and a reasoning vocabulary. Those are engine properties, so the module answers them instead of the exporter reading llama-server-shaped fields off the evaluated config.

### 2.2 The registry

`engines/__init__.py`:

```python
def engine_module(engine_type: str) -> EngineModule: ...   # raises UnknownEngineType
def known_engine_types() -> tuple[str, ...]: ...
def register(module: EngineModule) -> None: ...
```

Discovery: the package is scanned with `pkgutil.iter_modules`; each module that exposes a module-level `ENGINE_MODULE` (an `EngineModule` instance) is registered. Registration order is the sorted module name, so the registry is deterministic.

**Adding an engine is: write the module, drop it in `engines/`, add a YAML record.** No core logic changes — that is the feedback's acceptance criterion, and it is what the registry buys.

The core delegates at exactly four points:

| where | what it asks the module |
|---|---|
| the service, building the engine options | `resolve_identity(record, installable)` |
| the generator, per model | `knob_spec()`, `computed_knobs()`, `render(request)`, `agent_export(request)` |
| the record validation | "is this engine type known?" and "does this module accept this acquisition kind?" |
| the UI | `knob_spec()` for the generic form; the option list for the dropdown |

### 2.3 The record schema

`utils/installables/records.py` — one new field on `InstallableBase`:

```python
class InstallableBase(BaseModel):
    name: str
    label: str | None = None
    enabled: bool = True
    primary: bool = False
    engine: str | None = None      # ← the engine type; None = not an engine (the proxy)
    variant: str | None = None     # the selection key
    backend: str | None = None     # the accelerator affinity
```

Two independent discriminators, composed:

| discriminator | values | drives |
|---|---|---|
| `kind` | `github_release` / `docker_image` | the **factory** (how it is fetched and installed) |
| `engine` | `llama-server` / `radiance` / … | the **registry** (how it is run once acquired) |

`engine` is a free string in the framework (the framework cannot know the plugin's engine types); the *plugin* validates it against its own registry. The acquisition layer keeps its kind-agnosticism (ADR-042) untouched.

The YAML declares both, side by side:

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

### 2.4 The engine-option family

A record with an `engine` is an **engine option**. The service resolves the enabled ones into plain values:

```python
@dataclass(frozen=True)
class EngineOption:
    name: str                        # the installable name
    engine_type: str                 # "llama-server" | "radiance"
    key: str | None                  # the selection key (the record's `variant`)
    backend: str | None              # the accelerator affinity
    model_kinds: tuple[str, ...]     # from the module
    identity: EngineIdentity | None  # None = not installed
    order: int                       # the declaration order — the final tie-break

@dataclass(frozen=True)
class EngineIdentity:
    deployment: Deployment           # BINARY | CONTAINER
    ref: str                         # the binary path or the image ref
    version: str | None = None       # the installed release tag / image tag
```

This is the structured value that replaces the lossy `default_binary` string (smell 6). The core passes `EngineOption`s around; only the module interprets one.

`ModelKind` (the model-file vocabulary — `gguf`, `rad`) is a separate concept from the engine type, and replaces today's `Engine` enum:

```python
class ModelKind(StrEnum):
    GGUF = "gguf"
    RAD = "rad"

def model_kind_for_file(path: Path | None) -> ModelKind: ...
```

A module declares which model kinds it serves (`model_kinds`), so the mapping *kind → eligible engine types* comes from the registry, not from a table in the core.

### 2.5 The generalised cascade — a pure function

`engines/selection.py`:

```python
def select_engine_option(
    *,
    model_kind: str,
    options: Sequence[EngineOption],
    device: ComputeDevice | None,
    override_key: str | None,     # the per-model user choice
    recipe_type: str | None,      # the recipe's engine tag
    service_keys: Mapping[str, str],  # the service-level choice, per model kind
) -> EngineSelection: ...
```

No I/O, no globals, no service access — it takes values and returns a value. `EngineSelection` carries the chosen option, where the choice came from, and any error or warning:

```python
@dataclass(frozen=True)
class EngineSelection:
    option: EngineOption | None
    source: Literal["override", "recipe", "service", "default"]
    error: str | None = None
    warnings: tuple[str, ...] = ()
```

The rules, in order:

1. **Eligible** = the options whose `model_kinds` contain the model's kind.
2. **The per-model override wins.** If it names an eligible option, that is the selection. An override naming an unknown or ineligible option is an **error** with the reason (the model is skipped and the error is reported — the existing "invalid override" path).
3. **The recipe's engine tag narrows** the candidates to the options of that engine type. The service-level choice **for that model kind** then picks among them when it names one of them.
4. **The automatic pick** ranks the remaining candidates by:
   1. **affinity** to the effective device — the option whose `backend` matches the device's preferred backend wins. The affinity table is the accelerator's, not the engine's: `cuda → nvidia`, `vulkan → amd, intel`, `rocm → amd`, `cpu → any` (a CPU option is eligible on any device);
   2. then **installed** state;
   3. then **declaration order**.

   When no candidate is affinity-eligible, the selection is an error naming the option to install ("install `llama-server-cuda` via the Binaries page").
5. **An explicit choice is honoured even when it does not match the device's affinity** — the user knows better than the detector (an Intel iGPU next to an NVIDIA card can run the Vulkan build). The selection carries a warning.

The *affinity first, installed second* order is deliberate: on an NVIDIA box, the CUDA option is the right engine, and if it is not pulled the operator should be told to pull it rather than silently served by the CPU image. That is ADR-039's "fail loud on a misconfigured variant", carried over. *Open point 2 in §10.*

The **device** itself is a separate cascade (override > recipe > default recipe > the service's `default_device` > the smart auto-pick) that stays where it is — it is hardware-generic, not engine-specific. Its result is an input to this function.

### 2.6 The rendering contract

```python
@dataclass(frozen=True)
class EngineRenderRequest:
    option: EngineOption
    identity: EngineIdentity
    knobs: Mapping[str, Any]          # the resolved knob values
    files: DetectedFileSet             # the model's files (main / mmproj / draft)
    device: ComputeDevice | None
    model_kind: ModelKind
    extra: Mapping[str, Any] = field(default_factory=dict)   # the legacy binary path, etc.

@dataclass(frozen=True)
class EngineCommand:
    cmd: str
    cmd_stop: str | None = None
    check_endpoint: str | None = None
    proxy: str | None = None
    env: tuple[str, ...] = ()          # models.*.env (the host process)
    ttl: int = 0
    unload_timeout_s: int | None = None
    sidecars: tuple[SidecarFile, ...] = ()   # files written next to config.yaml
    warnings: tuple[str, ...] = ()
```

The generator assembles the llama-swap payload from the `EngineCommand` — `cmd`, `cmdStop`, `checkEndpoint`, `proxy`, `env`, `ttl`, `unloadTimeout` — and writes the sidecars. The *shape* of the payload is llama-swap's, so the core owns it; the *content* is the engine's.

`sidecars` generalises radiance's `radiance_config_path` / `radiance_config`: the radiance module returns the file it wants written beside `config.yaml`, and the generator writes it (and hashes it into the entry so a knob change makes `config.yaml` change — the mechanism ADR-044 relies on).

### 2.7 The knob machinery

`engines/knobs.py`:

```python
@dataclass(frozen=True)
class EngineKnob:
    name: str
    label: str
    kind: Literal["int","float","bool","str","select","mapping","model","list"]
    vocabulary: tuple[str, ...] = ()        # for kind == "select"
    hints: Mapping[str, str] = {}           # the per-value help (radiance's dtype hints)
    fields: tuple[EngineKnob, ...] = ()     # for kind == "model" (llama-server's `spec`)
    minimum: float | None = None
    maximum: float | None = None
    service_level: bool = True              # may be set in the service option slice
    per_model: bool = True                  # may be overridden per model
    help: str = ""
```

* **Validation** is generic: the spec validates a payload against the knob kinds, the vocabularies and the bounds, and raises a `KnobValidationError` naming the knob, the allowed values and the offending value. The module's vocabulary is the only source of truth — `kv_cache: "i8"` is rejected by llama-server because llama-server's spec says `q8_0|q4_0`, and `kv_cache_dtype: "q8_0"` is rejected by radiance because radiance's spec says `bf16|i8|i6r|i4r|fp8`.
* **The cascade** is generic too: `override > recipe > default recipe > service > computed`, with the *computed* layer produced by the module (`computed_knobs()` — llama-server's size-based `kv_cache` and `mmproj_offload` fallbacks).
* **The form** is generated from the spec. The widget mapping lives in the UI layer (`ui/_knob_form.py`), not in `engines/` — the spec is data, the widget is Streamlit.

The recipe payload becomes engine-agnostic:

```yaml
gemma4:
  match: "gemma4"
  engine: llama-server
  knobs:
    sampling: {temp: 1.0, top_p: 0.95, top_k: 64}
    chat_template_file: gemma-4-chat-template.jinja
    spec: {type: draft-mtp, n_max: 2}
```

`Recipe` keeps `match`, `engine` (the engine type) and `knobs: dict[str, Any]`. Two rules make the migration safe:

* A recipe **tagged** with an engine type is validated against that module's spec — a typo is an error.
* An **untagged** recipe's knobs are applied only to the modules that declare them; a knob a module does not know is ignored for that module (not an error). This preserves today's behaviour, where the llama-server default recipe's knobs simply do not apply to a radiance model.

The per-model override file keeps its free-form shape; its keys are knob names, validated against the selected module. An unknown key is now an **error** (the model is skipped with a message) rather than being silently ignored as today.

---

## 3. The delegation map — how the core loads and delegates

```
LlamaSwapService.regenerate_config(catalog)
 └─ build_config(catalog, recipes, overrides, options=BuildOptions)
     ├─ walk_models(catalog, recipes, options)        # the model-kind filter
     │    └─ for each matched recipe:
     │        ├─ module   = engine_module(recipe.engine)        # the registry
     │        ├─ selection= select_engine_option(...)            # the PURE cascade
     │        ├─ knobs    = resolve_knobs(module.knob_spec(), layers, module.computed_knobs(...))
     │        ├─ command  = module.render(EngineRenderRequest(...))
     │        └─ EvaluatedConfig(engine_type=…, selection=…, knobs=…, command=…)
     └─ build_entry(...)                              # the generic payload assembly
```

`BuildOptions` loses `default_binary` and `binary_variant` and gains:

```python
@dataclass(frozen=True)
class BuildOptions:
    repo_root: Path
    engine_options: tuple[EngineOption, ...]      # the resolved family
    device: ComputeDevice | None                  # the effective service default
    service_engine_keys: Mapping[str, str]        # the service-level choice, per model kind
    engine_knobs: Mapping[str, Mapping[str, Any]] # the service-level knob slices, per engine type
    kv_quant_over: int = ...
    mmproj_offload_over: int = ...
    health_check_timeout_s: int = 600
```

The service builds `engine_options` from its records (calling `resolve_identity` per record) and passes them down. The generator never touches an installable.

---

## 4. llama-server as a container engine — the original ask

### 4.1 The records

The three llama-server seeds flip to `docker_image`:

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
- kind: docker_image
  name: llama-server-cpu
  label: llama-server (CPU, official image)
  engine: llama-server
  variant: cpu
  backend: cpu
  image: ghcr.io/ggml-org/llama.cpp
  tag_pattern: "server,server-b[0-9]*"
  default_tag: server
- kind: docker_image
  name: llama-server-vulkan
  label: llama-server (Vulkan, official image)
  engine: llama-server
  variant: vulkan
  backend: vulkan
  image: ghcr.io/ggml-org/llama.cpp
  tag_pattern: "server-vulkan*"
  default_tag: server-vulkan
```

`tag_pattern` becomes a **comma-separated list of globs** (any match wins) — the CPU record needs it, because `server*` would also match `server-cuda*`. Verified against `fnmatch`: `server,server-b[0-9]*` matches `server` and `server-b4740`, and matches neither `server-cuda` nor `server-vulkan-b4740`.

The CUDA 12 image is the default (it runs on every driver from r525 up); `server-cuda13` is offered by the same record for hosts with driver r580+.

The record names, the variant keys and the backends are unchanged, so **every existing per-node override keeps working**: `merge_records` replaces a seed wholesale by name, so an operator who already has a `llama-server-cuda` override keeps their `github_release` record and their host binary until they delete the override. Nobody's engine changes under them.

### 4.2 The module

`engines/llama_server.py` implements `EngineModule` for the engine type `llama-server`, serving the model kind `gguf`. It renders **both** deployments, because the module owns the engine, not the deployment:

**binary** (today's command, byte-identical):

```
/home/…/installs/llama-server-cuda/current/llama-server \
  --model /home/…/blobs/<sha> \
  --mmproj /home/…/blobs/<sha2> \
  --chat-template-file /home/…/gemma-4-chat-template.jinja \
  --port ${PORT} --host 127.0.0.1 …
```

**container**:

```
docker run --init --rm \
  --name ${MODEL_ID} \
  -p 127.0.0.1:${PORT}:8080 \
  -v /home/…/blobs/<sha>:/models/model/qwen3-8b.gguf:ro \
  -v /home/…/blobs/<sha2>:/models/mmproj/mmproj-foo.gguf:ro \
  -v /home/…/gemma-4-chat-template.jinja:/models/template/gemma-4-chat-template.jinja:ro \
  --gpus all \
  -e CUDA_VISIBLE_DEVICES=0 \
  ghcr.io/ggml-org/llama.cpp:server-cuda \
  -m /models/model/qwen3-8b.gguf \
  --port 8080 --host 0.0.0.0 \
  --kv-unified --jinja -fa on --ctx-checkpoints 4 --cache-ram 16384
```

and the entry carries `cmdStop: docker stop --time 30 ${MODEL_ID}`, `checkEndpoint: /health`, `proxy: http://127.0.0.1:${PORT}`, `unloadTimeout: 60`, and **no** `env:` key (the device env rides inside the container, because llama-swap's `models.*.env` would land on the `docker` *client*).

The details and their reasons:

* **The container port is fixed at 8080** — the image's own default and the port its `HEALTHCHECK` probes. The host port is llama-swap's `${PORT}`.
* **The published port is bound to `127.0.0.1`** — the binary path bound llama-server to loopback; `-p ${PORT}:8080` would publish every model's port on every interface of the node. llama-swap's proxy is the only client.
* **`--host 0.0.0.0` inside** — `--host 127.0.0.1` would bind the container's loopback and nothing would reach it through the published port. The module therefore drops any `--port`/`--host` from the injected flag set and appends the container's own.
* **Four host paths become read-only bind mounts** — the main weight, the mmproj, the MTP draft and the chat-template file. The mount source is the *resolved* HF blob, not the snapshot symlink: the snapshot's symlink points at `../../blobs/<sha>`, outside the mount, and would dangle inside the container.
* **`--init`** so the container's PID 1 forwards SIGTERM and reaps the child; `cmdStop` stops the container rather than the `docker run` client (llama-swap's documented requirement).
* **GPU arguments** come from the host snapshot the framework already collects: `--gpus all` on the CDI path (Docker 29+), `--runtime nvidia --gpus driver=nvidia,count=all` on the legacy path. `count=all`, not `count=1`: the device pin is a `CUDA_VISIBLE_DEVICES` index *inside* the container, and with one GPU visible index 1 would not exist. Vulkan gets `--device /dev/dri` and `--group-add <render gid>` (resolved on the host with `getent`, as the radiance renderer does).
* **The `binary` knob survives** — an explicit binary path (the Prism fork, whose custom kernels serve the Bonsai ternary quantisation) renders *that model* as a binary entry, in a config file that also holds container entries.

### 4.3 The upstream facts that make this sane

Unchanged from round 1, re-verified: the official `server` family exists for all three backends; the entrypoint is `/app/llama-server` with `LLAMA_ARG_HOST=0.0.0.0` / `LLAMA_ARG_PORT=8080`; the container runs as **root**; all three images build with `GGML_BACKEND_DL=ON` + `GGML_CPU_ALL_VARIANTS=ON` (so the portable build is **not** slower than a native build); every flag the generator emits exists upstream; llama-swap's own `config.example.yaml` documents the `docker run` + `cmdStop` pattern with this very image.

---

## 5. Radiance and the proxy

### 5.1 Radiance becomes a member of the family

`radiance.py` moves to `engines/radiance.py` and implements the module interface:

* `engine_type = "radiance"`, `model_kinds = ("rad",)`.
* `resolve_identity()` — the image ref + the installed tag; **no** binary form (the base's binary branch is overridden to return `None`, and the record validation rejects a `github_release` record for the radiance engine with a clear message).
* `knob_spec()` — `tp`, `max_model_len`, `max_num_seqs`, `kv_cache_dtype` (`bf16|i8|i6r|i4r|fp8`, with the per-value hints), `gpu_headroom_mib`, `ttl_s`, `unload_timeout_s`, `stop_grace_s`, `check_endpoint`, `extra_docker_args`, `extra_config`.
* `render()` — today's command, unchanged, plus the YAML config file as a `sidecar`.
* `agent_export()` — the context window is the resolved `max_model_len`; no vision tower (the catalog has no separate mmproj for a `.rad`).

What changes for radiance: where it lives, and that it is now *selected* by the same cascade as everything else — by model kind (`.rad`) and by hardware affinity (AMD/ROCm) — instead of being a special branch in the generator and the config editor.

Its record gains the engine type and a selection key:

```yaml
- kind: docker_image
  name: radiance
  label: Radiance engine (container)
  engine: radiance
  variant: radiance
  backend: rocm
  image: stilldeadcode/radiance
  default_tag: latest
```

### 5.2 The records that are not engines

`engine: None` marks a record that is not an engine option. That is the llama-swap proxy, and it stays exactly as it is.

### 5.3 The llama-swap proxy is untouched

The `llama-swap` record stays the `primary: true` installable, acquired from `mostlygeek/llama-swap` as a GitHub release, with `engine: None`, `variant: None` and `backend: None`. It is not an engine option and never enters the cascade. `primary_installable()` keeps pointing at it, and `is_available()` keeps asking it for its `binary_path()`.

---

## 6. The records/installables layer — the rewrite

The six smells, and how each dies:

| smell | resolution |
|---|---|
| **1. the double merge** | The merge happens once, on the commit path, inside the store. The constructor no longer merges. |
| **2. the defensive restore** | The constructor starts from the seeds, *attempts* the user's records, and on failure keeps the seeds and records the error. There is nothing to restore: validation is front-loaded and pure, so a failure never mutated anything. |
| **3. validation and mutation in one method** | `validate_records()` is pure and raises before any mutation; the commit assigns the records and the installables once. |
| **4. two ways to sync `_installables` with `_records`** | One `_sync()` derives the installables from the records. There is no second derivation path. |
| **5. the hardcoded `github_release` filter** | The engine-resolution path never filters on the acquisition kind — only the factory does. The variant-key uniqueness check covers every record. The engine-type check is against the registry, not the kind. |
| **6. the lossy reduction** | `EngineOption` + `EngineIdentity` replace the single binary-path string. |

The new store — `services/llama_swap/record_store.py`:

```python
class RecordStore:
    """The merged installable records and the installables built from them.

    One merge, one sync, validate-then-commit.
    """

    def __init__(self, seeds, *, dirs: InstallDirs, secrets, engines: EngineRegistry) -> None: ...

    # --- reads ---
    @property
    def records(self) -> list[InstallableRecord]: ...
    @property
    def user_records(self) -> list[InstallableRecord]: ...
    @property
    def installables(self) -> dict[str, ServiceInstall]: ...
    @property
    def error(self) -> str | None: ...

    # --- writes: validate, then commit ---
    def load_user(self, raw: object) -> None:
        """Parse + validate the user's records. On failure: keep the seeds, record the error."""
    def set_user(self, records: list[InstallableRecord]) -> None:
        validate_records(records, seeds=self._seeds)   # pure; raises before any mutation
        merged = merge_records(self._seeds, records)   # the single merge
        self._sync(merged, list(records))              # the single sync chokepoint

    def _sync(self, records, user) -> None:
        self._records = list(records)
        self._user = list(user)
        self._installables = {r.name: build_installable(r, self._dirs, secrets=self._secrets)
                              for r in records if r.enabled}
```

`validate_records()` (pure, raises) checks:

* the names are unique;
* the **selection keys** (`variant`) are unique across *all* records, of either kind — this is the kind-agnostic replacement for the old `github_release`-only check;
* at most one record is `primary`;
* the `engine` type, when set, is known to the registry;
* the module accepts the record's acquisition kind (radiance rejects `github_release`);
* the `backend`, when set, is one the affinity table knows (`cuda`, `vulkan`, `rocm`, `cpu`).

The service delegates to the store and exposes the reads; `set_installable_records()` becomes a thin wrapper over `store.set_user()`.

---

## 7. Files and areas touched

### 7.1 Backend repo — `genesis-agent-backend`

**Framework — `genesis_worker/utils/`**

| file | change |
|---|---|
| `utils/installables/records.py` | add `engine: str | None = None` to `InstallableBase`; document the two discriminators. |
| `utils/installables/factory.py` | `tag_pattern` accepts a comma-separated list of globs (any match wins). |
| `utils/installables/records.py` (docstring) | the `tag_pattern` semantics. |
| `utils/gpu_docker.py` **(new)** | the shared helper turning `Hardware` into the container's GPU arguments (`--gpus all` vs `--runtime nvidia --gpus driver=nvidia,count=all`). ComfyUI's copy moves here so the plugins cannot drift. |
| `utils/process/docker.py` *(optional)* | follow the registry's `Link` header so the tag picker can page past 100 tags. |

**Plugin — the engine package (new)**

| file | change |
|---|---|
| `services/llama_swap/engines/__init__.py` | the registry: `pkgutil` discovery, `register`, `engine_module`, `known_engine_types`, `UnknownEngineType`. |
| `services/llama_swap/engines/base.py` | `ModelKind`, `Deployment`, `EngineIdentity`, `EngineOption`, `EngineCommand`, `SidecarFile`, `EngineRenderRequest`, `AgentModelInfo`, the `EngineModule` ABC. |
| `services/llama_swap/engines/knobs.py` | `EngineKnob`, `EngineKnobSpec`, the validation, the layer resolver. |
| `services/llama_swap/engines/selection.py` | `select_engine_option()` — the pure cascade — and `EngineSelection`. |
| `services/llama_swap/engines/llama_server.py` | the llama-server module: the knob spec, the identity resolution, the binary and container rendering, the agent export. |
| `services/llama_swap/engines/radiance.py` | the radiance module (moved from `services/llama_swap/radiance.py`). |
| `services/llama_swap/engines.py` | **deleted** — `Engine`/`engine_for_file` become `ModelKind`/`model_kind_for_file` in `engines/base.py` (a package and a module of the same name cannot coexist). |

**Plugin — the rewritten layer**

| file | change |
|---|---|
| `services/llama_swap/record_store.py` **(new)** | the store: one merge, one sync, validate-then-commit, the kind-agnostic validation. |
| `services/llama_swap/service.py` | the store replaces the four record fields and the three sync paths; the engine-option family (`engine_options()`); the selection; `is_ready_to_serve()` becomes kind-aware; the disable guard covers the active image; the service-level engine choice (per model kind). |
| `services/llama_swap/generate_config.py` | `BuildOptions` loses `default_binary`/`binary_variant` and gains the engine options + the device + the service knob slices; the evaluation delegates to the module; `build_entry()` assembles the payload from the `EngineCommand`; the sidecar writing generalises. |
| `services/llama_swap/options.py` | `LlamaSwapOptions` loses the `radiance: RadianceOptions` block and gains `engines: dict[str, dict[str, Any]]` (the per-engine-type knob slices) and the service-level engine choice (a mapping from model kind to the wanted selection key). The legacy `radiance:` slice is read once and folded in, with a deprecation warning. |
| `services/llama_swap/recipes.py` | `Recipe` loses the flat llama-server fields and the nested `radiance:` block and gains `knobs: dict[str, Any]`; `engine` becomes the engine type (a string). |
| `services/llama_swap/export_pi_config.py` | reads the module's `agent_export()` instead of the llama-server-shaped fields. |
| `services/llama_swap/data/installables.yaml` | the three llama-server records flip to `docker_image`; radiance gains `engine`/`variant`/`backend`; the proxy is unchanged. |
| `services/llama_swap/data/recipes.yaml` | the migration: every recipe's engine knobs move under `knobs:`, and `engine: llama_server` becomes `engine: llama-server`. |

**Plugin — the UI**

| file | change |
|---|---|
| `ui/_knob_form.py` **(new)** | the generic knob form: a widget per knob kind, driven by the module's spec. Replaces the hand-written llama-server and radiance override forms. |
| `ui/config_editor.py` | the per-model override form becomes the generic one; the model list shows the resolved engine (option key + deployment); the "no engine available" warning names the option to install. |
| `ui/status.py` | the "Variant" section becomes an "Engine" section: one dropdown **per model kind**, each listing the engine options for that kind (key, engine type, deployment, backend) plus "auto"; it shows the resolved engine and why; it warns when the CUDA option is selected and the host exposes no GPU to containers. |
| `ui/binaries.py` | the record form gains an "Engine type" field (the registry's known types, plus "(not an engine)"); the tag-pattern help mentions the comma-separated list. |
| `ui/recipes_view.py` | the recipe editor renders the knob form for the recipe's engine type. |

**Tests**

| file | change |
|---|---|
| `tests/test_engine_registry.py` **(new)** | the discovery, the duplicate registration, the unknown engine type. |
| `tests/test_engine_selection.py` **(new)** | the pure cascade's table test (see §8.2). |
| `tests/test_engine_knobs.py` **(new)** | the generic validation and the layer resolver. |
| `tests/test_llama_server_engine.py` **(new)** | the llama-server module: the knob spec, the identity resolution, the binary rendering (unchanged), the container rendering. |
| `tests/test_radiance_engine.py` | rewritten against the module interface; the rendered output must be unchanged. |
| `tests/test_llama_swap_installables.py` | the seeds, the store, the kind-agnostic validation, the engine-type validation. |
| `tests/test_service_llama_swap.py` | the engine options, the selection, the kind-aware readiness, the disable guard. |
| `tests/test_generate_config.py` | the pipeline delegating to the modules; the generic payload assembly. |
| `tests/test_binaries_page_dialog.py` | the engine-type field in the record form. |
| `tests/test_recipes_bundled.py` | the migrated `recipes.yaml` still resolves to the same knobs. |

**Docs**

| file | change |
|---|---|
| `docs/arch/adr-060-llama-swap-engine-registry.md` **(new, written)** | the ADR. |
| `docs/arch/adr-042-user-tracked-llama-cpp-forks.md` | a revision note: §8's exclusion is withdrawn by ADR-060. |
| `docs/arch/plans/plan-062-llama-swap-engine-registry.md` **(new, after approval)** | this plan, filed in the repo. |
| `README.md` | the engine family, the installables, the tag policy, the container prerequisites. |
| `AGENTS.md` | "Host / environment gotchas": the NVIDIA Container Toolkit is a prerequisite for the CUDA container. |

### 7.2 Toolkit repo — `genesis-infrastructure-toolkit` (separate PR, read-only here)

| file | change |
|---|---|
| `.../playbooks/tasks/install_nvidia_container_toolkit.yml` **(new)** | install + configure the NVIDIA Container Toolkit, gated on `nvidia-smi -L` succeeding; skip cleanly on AMD/CPU-only nodes. |
| `.../playbooks/bootstrap_node.yml` | wire it in next to `install_docker.yml`. |

Nothing else in the toolkit changes: Docker is already installed and the daemon verified, and the UFW/Docker firewall repair is already there — and it does not apply here, because llama-swap publishes the model's port *on the host* (bound to `127.0.0.1`) and reaches it over loopback.

---

## 8. Phases

Each phase ends green on the gate and is independently reviewable.

**Phase 1 — the records layer rewrite + the engine-type discriminator.**
`utils/installables/records.py` gains `engine`; `record_store.py` lands with one merge / one sync / validate-then-commit; the service delegates to it; the six smells are gone. The engine type is *recorded* but not yet acted on. **Behaviour is unchanged.**

**Phase 2 — the engine package: the registry, the module interface, the identity resolution.**
`engines/base.py`, `engines/__init__.py`, the two modules with their knob specs and identity resolution; the service builds the engine-option family. The rendering still goes through the old path (an adapter), so the generated config is unchanged.

**Phase 3 — the pure cascade + the delegation.**
`engines/selection.py` and the generator's delegation to the modules; the llama-server and radiance modules render (the binary deployment and the radiance container, unchanged output); the lossy `default_binary` reduction is deleted. The selection resolves to the same binary as today.

**Phase 4 — the knob machinery + the recipe/options migration.**
`engines/knobs.py`; `Recipe.knobs`; `recipes.yaml` migrated; the service options carry the per-engine slices (with the legacy `radiance:` read folded in); the generic knob form replaces the two hand-written forms; the pi export goes through `agent_export()`.

**Phase 5 — llama-server as a container engine.**
The three records flip to `docker_image`; the module renders the container deployment; the device env moves into the container; the port/host handling; `cmdStop`; the tag policy; the `binary` knob still wins for its model.

**Phase 6 — the UI.**
The Status page's engine section, the Binaries page's engine-type field, the recipes view's knob form.

**Phase 7 — the toolkit prerequisite** (separate repo, separate PR) **and the docs.**

### 8.1 Phase-2 handoff (what phases 3 and 4 inherit)

Phase 2 landed the engine package; the notes below are the deltas from
the file list in §7.1 that the later phases build on.

* **`engines/knobs.py` exists already**, holding `EngineKnob` and
  `EngineKnobSpec` as data. Phase 4 adds the validation and the layer
  resolver to that file, not a new one.
* **`DetectedFileSet` lives in `engines/base.py`** (the render request
  carries it), re-exported from `generate_config.py`. Phase 3 moves the
  evaluation into the modules with it.
* **`ModelKind` replaced the `Engine` enum.** `DetectedFileSet.engine`
  is now `model_kind`, `EvaluatedConfig.engine` is now `model_kind`,
  and `Recipes.resolve(engine=...)` is now `resolve(model_kind=...)`.
* **`Recipe.engine` is a plain string** — the tag still names the model
  kind, in the vocabulary the bundled recipes use (`llama_server` /
  `radiance`); `recipes._RECIPE_ENGINE_TAGS` maps a kind to its tag.
  Phase 4 replaces the tag with the engine type and drops the map.
* **`engine_types.py` is gone.** The registry is the source of truth for
  the engine types and their acquisition kinds
  (`engines.engine_acquisition_kinds()`); the record store validates
  against it.
* **The service-level engine choice is per model kind**, not global
  (the plan-gate revision): the cascade takes
  `service_keys: Mapping[str, str]` and the option slice maps a model
  kind to the wanted selection key. Phases 3 and 4 carry that shape.

### 8.2 Phase-3 handoff (what phases 4 and 5 inherit)

Phase 3 landed the pure cascade and the delegation; the notes below are
the deltas from the file list in §7.1 that the later phases build on.

* **`engines/selection.py` exists already**, holding
  `select_engine_option()` and `EngineSelection`. The cascade is pure:
  no I/O, no globals, no service access. It takes
  `service_keys: Mapping[str, str]` (the plan-gate revision) and returns
  the chosen option, its source (`override` / `recipe` / `service` /
  `default`), the error and the warnings.
* **The affinity table lives in the cascade**, keyed by the option's
  backend (`cuda` → nvidia, `vulkan` → amd/intel, `rocm` → amd, `cpu` →
  any). The automatic pick ranks the affinity-eligible candidates by
  affinity, then by install state, then by declaration order. The CPU
  build is the fallback on any device.
* **`BuildOptions` lost `default_binary` and `binary_variant`** and
  gained `engine_options`, `device` (the effective service default;
  `service_default_device` is gone), `service_engine_keys` and
  `engine_knobs`.
* **The rendering lives in the modules.** The llama-server command
  builder moved to `engines/llama_server.py`; the radiance command and
  its YAML file moved to `engines/radiance.py` (the file is returned as
  a `SidecarFile` and the generator writes it and hashes it into the
  entry). The core assembles the llama-swap payload from the
  `EngineCommand`; the payload key order is unchanged.
* **`FieldSource` moved to `engines/knobs.py`** (re-exported from
  `generate_config.py`): the provenance of a resolved knob.
* **The per-model override key that names the engine option is
  `engine`** (`overrides.<entry>.engine`), the selection key of the
  option. Phase 4 validates the override keys against the module's spec.
* **The legacy path is the absence of engine options.** With no variant
  setting the framework-managed llama-server binaries do not enter the
  cascade, and the generator falls back to `default_binary_rel` — the
  pre-variant workflow, unchanged.
* **An operator's override of a seed record inherits the seed's engine
  type** when it does not declare one: the override replaces how the
  artefact is acquired, not which engine runs it. A new record must
  declare its engine type (the Binaries page's form, phase 6).
* **The radiance path passes no device to the cascade**: radiance models
  carry no device pin (the container selects its own GPU through
  `ROCR_VISIBLE_DEVICES`), so the host's accelerator does not gate the
  choice. The cascade still rejects a rad model on a non-AMD host when
  it is given a device.
* **A container engine pulls its image on first start**, so a
  not-installed image does not skip the model; a host binary has to be
  there, so a not-installed binary is an error (ADR-039 Q3).

---

## 9. QA plan

### 9.1 The in-repo gate (must all pass)

```
uv run pytest -q
uv run pyright
uv run ruff check genesis_worker
uv run ruff format --check genesis_worker
```

(`make test` is the first three; `AGENTS.md` names all four as the gate. `ruff check --fix` + `ruff format` run first, then the gate is re-run.)

### 9.2 The tests to write

**The pure cascade — the centrepiece (`tests/test_engine_selection.py`).** A table-driven test over the whole decision space, with no fixtures beyond plain values:

| model kind | device | override | recipe type | service key (for that kind) | expected |
|---|---|---|---|---|---|
| gguf | nvidia 0 | — | — | — | the CUDA option (affinity), source `default` |
| gguf | nvidia 0 | — | — | `cpu` | the CPU option, source `service` |
| gguf | nvidia 0 | `cpu` | — | `cuda` | the CPU option, source `override` (an explicit choice beats the service default) |
| gguf | nvidia 0 | — | `llama-server` | — | the CUDA option, source `recipe` |
| gguf | amd 0 | — | — | — | the Vulkan option, source `default` |
| gguf | amd 0 | — | — | — | with only the CUDA option installed → the CUDA option, source `default`, **not installed** → the selection reports the install error |
| rad | amd 0 | — | — | — | the radiance option, source `default` |
| rad | nvidia 0 | — | — | — | the radiance option is not affinity-eligible → the selection reports "no eligible engine option for a rad model on this host" |
| gguf | nvidia 0 | `nope` | — | — | an error: the override names an unknown option |
| gguf | nvidia 0 | — | `llama-server` | `radiance` | the kind's service key is not in the recipe's narrowed candidates → the affinity pick, source `recipe` |
| gguf | cpu | — | — | — | the CPU option, source `default` |

Plus the pure-function guarantees: the same inputs always give the same output; the function does not mutate its inputs; it touches no filesystem, no clock and no service.

**The record store (`tests/test_llama_swap_installables.py`).**

* A failed validation leaves the state untouched: the records and the installables are exactly what they were before the call.
* One merge: the constructor's records equal `merge_records(seeds, user)` — asserted once, not twice.
* The selection-key uniqueness check covers a `docker_image` record and a `github_release` record with the same key → rejected.
* An unknown engine type → rejected, with the known types in the message.
* A `github_release` record for the radiance engine → rejected ("the radiance engine has no host-binary deployment").
* A malformed record → the seeds stay active and the error is reported (the Binaries page shows it) — the state is *not* "restored", because nothing was mutated.

**The modules (`tests/test_llama_server_engine.py`, `tests/test_radiance_engine.py`).**

* The llama-server knob spec rejects `kv_cache: "i8"` and accepts `q8_0`/`q4_0`; the radiance spec rejects `kv_cache_dtype: "q8_0"` and accepts `bf16|i8|i6r|i4r|fp8`.
* The identity resolution: an installed image → `<repo>:<installed tag>`; an uninstalled image → `None`; a GitHub release with a binary → the binary path; a GitHub release without one → `None`.
* The binary rendering is byte-identical to today's output (a golden comparison against the current generator for a fixed input).
* The container rendering: the docker head carries `--name ${MODEL_ID}`, `--init --rm`, `-p 127.0.0.1:${PORT}:8080`, one `-v <host>:<container>:ro` per mounted file, the image ref, and the llama-server flags after it; the model/mmproj/draft/template paths are the container paths; `--port 8080 --host 0.0.0.0` is present and the operator's `--port ${PORT}`/`--host 127.0.0.1` are gone; the device env is `-e CUDA_VISIBLE_DEVICES=0` and **not** a `models.*.env` entry; `--gpus all` on the CDI shape and `--runtime nvidia --gpus driver=nvidia,count=all` on the legacy shape; `--device /dev/dri` + `--group-add <gid>` on Vulkan; nothing GPU-ish on CPU.
* The radiance rendering is unchanged (a golden comparison).
* The radiance module returns its YAML config file as a sidecar and the generator writes it and hashes it into the entry.

**The knob machinery (`tests/test_engine_knobs.py`).**

* The generic validation: the kinds, the vocabularies, the bounds, the nested `model` kind, the mapping kind.
* The layer resolver: `override > recipe > default recipe > service > computed`, and the per-knob provenance.
* A tagged recipe with a knob the module does not declare → an error; an untagged recipe with such a knob → ignored for that module.
* A per-model override with an unknown key → an error naming the key (today it is silently ignored).

**The registry (`tests/test_engine_registry.py`).**

* The discovery finds both modules; `engine_module("llama-server")` and `engine_module("radiance")` return the right instances.
* An unknown engine type raises `UnknownEngineType` naming the known types.
* A duplicate registration raises.
* A drop-in test module is discovered and registered — the acceptance criterion for "adding an engine needs no core change".

**The migration (`tests/test_recipes_bundled.py`).**

* Every bundled recipe still resolves to the same effective knobs as before the migration (a golden comparison of the resolved knob maps).

### 9.3 The manual / host checks

1. **Pull** — `docker pull ghcr.io/ggml-org/llama.cpp:server-cuda`; the pull is the only heavy step.
2. **Generate** — select the CUDA option, regenerate, read `config.yaml`: the cmd is a `docker run` of the image, with the mounts and `-e CUDA_VISIBLE_DEVICES=0`.
3. **Start** — start llama-swap, `curl http://127.0.0.1:<port>/v1/models` through the proxy.
4. **GPU** — `docker exec` into the container; `nvidia-smi` sees the card, and the *right* card when a device pin is set.
5. **Unload** — trigger an unload; the container is gone (`docker ps -a`): `cmdStop` did its job and `--rm` cleaned up.
6. **Ports** — the published port is bound to `127.0.0.1` only (`ss -ltnp`).
7. **Family** — add a throwaway engine module in `engines/` plus a YAML record; it appears in the engine dropdown and can be selected for a model, with **no** core change (the acceptance test for the registry).
8. **Host prerequisites** — on a node without the NVIDIA Container Toolkit, the Status page warns and the container falls back to the CPU rather than failing silently.
9. **Vulkan (AMD node)** — the container sees the render node and picks the right device; record whether the image's Mesa drives the host's kernel driver (the one genuinely uncertain item).
10. **Migration** — a node with an existing `llama-server-cuda` sidecar override keeps the binary as the resolved engine; removing the override switches it to the image.

---

## 10. Open points, with a recommended default

Per the repo's ADR convention, these carry a recommendation; approving the ADR confirms them.

1. **The service-level choice's granularity.** One global choice (the option's selection key, applied to every model kind for which the option is eligible) versus one choice *per model kind*. **Decided (Gen, plan gate 2026-12-27): one choice per model kind.** The service option slice maps a model kind to the wanted selection key, the pure cascade takes that mapping instead of a single key, and the Status page offers one dropdown per model kind. The planner had recommended one global key; the override stands.
2. **The automatic pick's order: affinity first, installed second.** **Recommended: as stated** — on an NVIDIA box the CUDA option wins and, if it is not pulled, the operator is told to pull it rather than being silently served by the CPU image (ADR-039's "fail loud"). The alternative (installed first) never fails, but can silently degrade a 100× slower engine.
3. **The selection key's name.** `variant` (unchanged) versus `key`/`option`. **Recommended: keep `variant`** — renaming invalidates every per-node sidecar written by earlier versions and buys nothing.
4. **Does radiance get a selection key?** **Recommended: yes** (`variant: radiance`) — uniformity, and it lets a per-model override name the radiance option explicitly.
5. **The recipe payload's shape.** The engine knobs move under a `knobs:` block in `recipes.yaml`. **Recommended: yes** — it is what makes the core engine-agnostic. The alternative (keeping the flat llama-server fields and adding a nested block per engine) keeps a per-engine schema in the core, which is the thing being removed.
6. **The settings shape for the service-level engine knobs.** `LlamaSwapOptions.radiance` becomes `LlamaSwapOptions.engines["radiance"]` (the env path `GENESIS_SERVICES__LLAMA_SWAP__ENGINES__RADIANCE__TP`). **Recommended: yes, with a one-time read of the legacy key** and a deprecation warning, so the existing `.env` on the nodes keeps working.
7. **Is an explicit choice allowed to contradict the hardware?** **Recommended: yes, with a warning** — the user may know something the detector does not (an Intel iGPU beside an NVIDIA card).

---

## 11. Risks

| # | risk | severity | mitigation |
|---|---|---|---|
| 1 | **The scope is far larger than "swap binaries for images".** The recipe schema, the service option shape, the override forms, the config editor, the recipes view and the record layer all move. | high | Seven phases, each green and independently reviewable; phases 1–4 change no rendered output, so the risky part (the container switch) lands last. |
| 2 | **The migration of `recipes.yaml` and of the settings shape breaks a node's configuration.** | high | The migration is mechanical and covered by a golden test (the resolved knobs must be identical before and after); the legacy `radiance:` option slice is read once with a deprecation warning. |
| 3 | **The generic knob form is a regression against the two hand-written forms.** | high | The form is generated from the same data the validator uses, so a knob cannot be rendered that the engine would reject; the UI is reviewed per engine type before the phase lands. |
| 4 | **The fleet nodes have no NVIDIA Container Toolkit** — a CUDA container would start and run on the CPU. | high | The toolkit PR is part of this change, not a follow-up. The Status page warns when the CUDA option is selected and the host exposes no GPU to containers. |
| 5 | **The registry's auto-discovery is implicit** — a module that fails to import breaks the service's construction. | medium | The discovery catches an import error per module and records it (the Binaries page shows it) instead of taking the registry down; a module with a duplicate engine type is a hard error at registration. |
| 6 | **The container's Mesa (Ubuntu 24.04) may not drive the host's kernel driver** on the AMD nodes. | medium | Verify on `archdesktop` before rollout; the fallback is radiance (ROCm), already the AMD path. |
| 7 | **A pinned image tag older than the flag set refuses to start** (`--cache-ram`, `--ctx-checkpoints`, …). | medium | The default tag is the floating one; the pinned tags offered are recent; the failure is loud and names the flag. |
| 8 | **The published model port** — `-p ${PORT}:8080` would publish every model's port on every interface. | medium | Bound to `127.0.0.1`. The radiance renderer publishes on `0.0.0.0`; narrow that too in a follow-up. |
| 9 | **The image is a moving target** — `server-cuda` is re-pushed on every upstream build. | medium | The picker offers the pinned `-bNNNN` builds; the installed tag is recorded in `<state_dir>/current`. |
| 10 | **Sharded GGUFs are not served** — the catalog already emits one entry per shard. | low | **Closed (2026-12-28).** The shard-family follow-up groups the weight files of one variant into a family: one entry per variant, every shard mounted side by side under its catalog name, and the binary deployment loads the family from a directory of links. See the amendment in ADR-060. |
| 11 | **The registry's tag list is paginated** (100/page; the client reads one page). | low | The floating tags and the recent pinned builds are on page 1. Optional: follow the `Link` header. |
| 12 | **The selection rules are new and could surprise.** "Affinity first" means an operator who installed only the CPU image gets a loud error on an NVIDIA box. | low | The error names the option and the Binaries page. Open point 2 puts the alternative on the table. |
| 13 | **The upstream image's entrypoint and flags drift** with upstream releases. | low | The entrypoint is `/app/llama-server` and the flags are long-lived upstream flags; a drift shows as a container that exits at start, visible in the llama-swap log. |
| 14 | **The `hardcoded_flags` override loses `--port`/`--host` in container mode.** | low | The module substitutes the container's own `--port`/`--host`; the Status caption says so; the config editor shows the effective cmd. |

---

## 12. The ADR

`docs/arch/adr-060-llama-swap-engine-registry.md` (written at the plan gate, committed with this plan). Nygard format, sequential 060 (the highest existing ADR is 059), per `AGENTS.md`.

It replaces the round-1 draft (rejected at the plan gate, never committed, never accepted) — the round-1 ADR was "llama-server as the official docker image", a strictly narrower decision than the registry the feedback asks for, so it is rewritten rather than superseded by a second ADR.

Its decision, in one paragraph: **inference engines are modules in `services/llama_swap/engines/`, discovered and registered by a registry keyed by engine type; an installable record carries two independent discriminators — the acquisition `kind` (the factory) and the engine type (the registry) — and the deployment follows from the kind; the engine for a model is chosen by a pure cascade over the model kind, the hardware affinity and the user's choices, with the option resolved into a structured identity instead of a binary path; each module owns its command rendering, its knob vocabulary and its identity resolution, so the core never names a dtype or a quant flag; the records/installables layer is rewritten with one merge, one sync and validate-then-commit; llama-server becomes a container engine on the official `ghcr.io/ggml-org/llama.cpp` images and radiance becomes one member of the same family; the llama-swap proxy stays untouched as the primary installable.** It amends ADR-042 §8.

Per `AGENTS.md`, the ADR needs Gen's approval before the code lands, and this plan goes into `docs/arch/plans/plan-062-llama-swap-engine-registry.md` once the plan is approved.

---

## 13. Phase 1 — what landed (2026-12-27)

Branch `se/t-s91mha-llama-cpp-docker`. The records layer is rewritten and the
engine type is recorded and validated; nothing acts on it yet.

**Files**

- `genesis_worker/utils/installables/records.py` — `engine: str | None` on
  `InstallableBase`; the two discriminators and the `tag_pattern` comma-list
  documented.
- `genesis_worker/utils/installables/factory.py` — `tag_pattern` takes a
  comma-separated list of globs; any match wins.
- `genesis_worker/services/llama_swap/record_store.py` **(new)** — the
  store: one merge, one sync, validate-then-commit.
- `genesis_worker/services/llama_swap/engine_types.py` **(new)** — the engine
  types this plugin knows and the acquisition kinds each accepts. The
  registry (phase 2) replaces this table.
- `genesis_worker/services/llama_swap/service.py` — delegates to the store;
  `set_installable_records()` is a thin wrapper over `store.set_user()`.
- `genesis_worker/services/llama_swap/ui/binaries.py` — the record form
  preserves the `engine` field on edit (the engine-type field itself is
  phase 6).
- Tests: the store tests in `test_llama_swap_installables.py`; the
  comma-list tag pattern and the `engine` field in `test_installables.py`.

**The smells**: the double merge, the defensive restore, the validation and
the mutation in one method, and the two sync paths are gone. The hardcoded
`github_release` filter is gone from the validation — the selection keys are
unique across every record, of either kind. The lossy reduction stays until
phase 3.

**The validation rules now in force** (§6): names unique; the selection keys
unique across every record, of either kind; `auto` reserved; at most one
enabled primary; the engine type known; the engine accepts the record's
acquisition kind. *The "backend is one the affinity table knows" check is
deferred to phase 3, where the affinity table lives.*

**No behaviour change**: the generated `config.yaml`, the installables, the
resolved binary and every error path are byte-identical before and after
(checked by a before/after probe over the service's reads and the generated
config).

**The gate**

```
uv run pytest -q     → 1961 passed, 3 failed, 38 deselected
uv run pyright       → 0 errors
uv run ruff check    → clean
uv run ruff format   → clean
```

The three failures are pre-existing on `main` and unrelated: the
`GENESIS__NTFY__URL` tests (see plan-060 §10.2).
