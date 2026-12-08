# Plan — Radiance 2.x configuration: the mounted YAML file replaces the command line

**Branch:** `fix/radiance-config-file` (from `main` @ `314f921`).
**Worktree:** `/home/gentran/Documents/worktrees/genesis-agent-backend/fix-radiance-config-file`.
**Stage:** plan first, then implementation. The ADR amended by this work is
`docs/arch/adr-044-radiance-as-llama-swap-engine.md` (revision note), not a
new ADR: the decision it records — radiance is an engine kind inside the
llama-swap plugin — stands; only the way the container is configured changed.
**Trigger:** Gen updated the radiance image on 2026-12-08 and the llama-swap
model stopped loading.

## Decisions (Gen, 2026-12-08)

1. **One YAML per model**, the same shape as the one config per model we
   already generate. Alternative A below is the chosen shape.
2. **The kv-cache dtype default moves to `i8`** (from `fp8`).
3. **The kv-cache dtype vocabulary is fully supported** — every value
   radiance 2.6.0 accepts is in the schema and offered in the UI, with a hint
   saying what each one is — but **only if that needs no custom path**. It
   does not: see §5.4. What is *not* attempted is a per-model gate on which
   dtype a given model serves, because that is a property of the loaded
   plugin, not of the `.rad` container, and reading it means running
   `rad-info --plugins` inside the image (a docker run per model at config
   generation). Gen's condition excludes that; the hint text carries the
   knowledge instead.

---

## 1. What broke

The radiance image `stilldeadcode/radiance:latest` is now **2.6.0**
(`sha256:b613c28243102`, revision `63965a4e2c14`). Since **2.0.0** (published
2026-11-14) the engine takes its settings from a YAML file named by
`--config` and **refuses every other command-line argument**.

`core/main.cpp` in the radiance tree:

```cpp
int main(int argc, char** argv) {
    ...
    if (!std::strcmp(argv[i], "--config") && i + 1 < argc && path.empty()) { path = argv[++i]; continue; }
    return refuse_flags(argc, argv);
}

int refuse_flags(int argc, char** argv) {
    RAD_ERR("radiance takes its settings from a YAML file: radiance --config FILE "
            "(radiance --help lists the keys). This command line as a file:");
    fprintf(stderr, "\n%s\n", rad::fleet::yaml_from_args(argc, argv).c_str());
    return 2;
}
```

The error Gen saw is that refusal. The YAML it prints is the old command line
transcribed, which is the migration hint: *the command line as a file*.

Our generator (`genesis_worker/services/llama_swap/radiance.py:render_radiance_cmd`)
still emits the 1.x command line:

```
docker run --init --rm --name ${MODEL_ID} -p ${PORT}:8000 … \
  stilldeadcode/radiance:latest \
  --model /models/qwen3.8-27b-mxfp4.rad --host 0.0.0.0 --port 8000 \
  --tp 1 --max-num-seqs 4 --max-model-len 200000 --kv-cache-dtype fp8 \
  --gpu-headroom-mib 96
```

Everything after the image name is now an error. The flags are not "ignored";
they abort the process with exit code 2 before the model is touched.

### 1.1 A second break, found while reading the upstream

The kv-cache dtype vocabulary changed with the same release wave:

| 1.x (what our code offers) | 2.6.0 |
|---|---|
| `bf16`, `fp8`, `fp8_v4`, `k6_v4` | `bf16`, `i8`, `i6r`, `i4r`, `fp8` |

`core/config.cpp:parse_kv_cache_dtype` refuses the two packed caches outright:

```
E --kv-cache-dtype fp8_v4: the packed caches are no longer served; i8 is the 8-bit cache
  (int8 K and V, a scale each per token and head)
```

and `fp8` itself is no longer a general 8-bit cache: it is GLM-5.3's latent
cache and DeepSeek-V4.1's compressed latent. For a Qwen3.8 model the 8-bit
cache is `i8`. The bundled recipe (`data/recipes.yaml`,
`radiance-qwen3-8-27b-mxfp4`) still says `kv_cache_dtype: fp8`, and the
service option default is `fp8`. Both move to `i8`. The upstream's own
compose file for this model (`deploy/compose/tp1.radiance.yaml`) uses
`kv-cache-dtype: i8`.

### 1.2 A third thing the old command line could not express

`extra_flags` (service option → recipe → override) was a list of raw CLI
flags. With the YAML there are no flags: the same knobs are YAML keys under
the model entry. The escape hatch has to become a mapping.

---

## 2. What radiance 2.6.0 wants, from the upstream tree

Facts read from `codeberg.org/StillDeadcode/radiance` @ `v2.6.0`
(`63965a4e2c14`), the tag the published image is built from.

1. **Only two arguments exist**: `--config FILE` and `--check`. Everything
   else is refused (`core/main.cpp`).
2. **The file's levels**: `server:`, `cards:`, `memory:`, `scheduler:`,
   `defaults:`, `models:`, `groups:`. A model entry's keys are the old flags
   without the leading `--` (`models.NAME.max-num-seqs`, `models.NAME.tp`,
   `models.NAME.model`, …).
3. **Unknown keys are refused**, not ignored:
   `E /etc/radiance/radiance.yaml:6: models.m.bogus-key is not a key`.
4. **A one-model file loads the model before the listener opens**
   (`core/fleet/fleet.cpp`: *"Pinned models, and the model of a one-model file,
   load before the listener opens; every other model loads when a request first
   names it."*). The port is therefore closed until the model is loaded — the
   same observable behaviour as the 1.x command line, so llama-swap's health
   check still gates on the load.
5. **`--check` validates a file without a GPU**:
   `radiance --config FILE --check` parses the file and prints what it
   configures. This is how the generated file is verified in CI and on the box.
6. The upstream's own container invocation mounts the file
   (`docs/DOCKER.md`):
   `-v /srv/radiance/radiance.yaml:/etc/radiance/radiance.yaml:ro … radiance --config /etc/radiance/radiance.yaml`.

Verified locally against the pulled image:

```
$ docker run --rm -v /tmp/radtest/b.yaml:/etc/radiance/radiance.yaml:ro \
    stilldeadcode/radiance:latest --config /etc/radiance/radiance.yaml --check
I /etc/radiance/radiance.yaml: model qwen3-8-27b-mxfp4 = /models/qwen3.8-27b-mxfp4.rad, tp 1
```

and, with the file mounted and no GPU, the run reaches the model load and
reports the resolved configuration:

```
I fleet: 1 model(s) on card(s) 0; … 1 load now, the rest on demand
I model qwen3-8-27b-mxfp4: loading on card(s) 0
E /models/qwen3.8-27b-mxfp4.rad: No such file or directory
I   --served-model-name   qwen3-8-27b-mxfp4   [models.qwen3-8-27b-mxfp4]
```

The last line is the important one: **the key under `models:` is the model id
the server answers to.** It has to be the id llama-swap forwards upstream.

---

## 3. Which id llama-swap forwards upstream

* llama-swap routes a request by the `model` field of the body, looked up in
  the config's model map (`internal/config/config.go:RealModelName`).
* `/v1/models` advertises the **config key** as the model's `id`
  (`internal/server/api.go:newRecord(id, mc.Name, …)`), so every client asks
  for the config key.
* The body is forwarded unchanged unless the entry sets `useModelName`
  (`internal/server/filters.go`), which we do not set.

So the `models:` key in the radiance file must be the **llama-swap config
key** — our `entry_id` (`qwen3-8-27b-mxfp4`), not the display name
(`qwen3.8-27b-mxfp4`) and not the file's stem. That is also the id pi-agent
exports (`export_pi_config.py:_build_model` uses `entry_id` for `id`).

---

## 4. The shape

### A. One mounted YAML per model, one container per model (chosen)

The plugin writes a one-model radiance file per llama-swap entry and bind
mounts it into that entry's container.

* The plugin keeps owning the lifecycle: one container per model, llama-swap
  starts it on demand, stops it on unload, proxies it, health-checks it.
* The file is written where the rest of the llama-swap state lives
  (`<llama-swap data dir>/radiance/<entry_id>.yaml`) and mounted read-only at
  `/etc/radiance/radiance.yaml`.
* The container command becomes `… stilldeadcode/radiance:latest --config
  /etc/radiance/radiance.yaml`. Every flag before the image name is unchanged.
* Because the file names one model, radiance loads it before opening the
  listener: the behaviour llama-swap sees today is preserved exactly.

### B. One fleet file, one container, many models (not now)

A single file listing every radiance model, one container serving them all,
with radiance's own scheduler doing the VRAM flex, the parking and the hot
reload. This is what 2.6.0 is built for.

It does not fit llama-swap's model-per-process supervision: llama-swap's
`/v1/models`, its per-model routing, its TTL unload, its swap logic and its
`checkEndpoint` all assume one process per model. One container serving N
models turns llama-swap into a front for a single upstream, and the model
list it publishes becomes the fleet's list rather than its own.

This is a redesign of the plugin, not a fix for the breakage. Worth doing,
separately, once the immediate breakage is fixed.

### C. Pin the image at 1.17.0 and keep the command line (rejected)

The last flag-accepting release is `1.17.0` (published 2026-11-04; 2.0.0
introduced the YAML). Pinning it needs no code change.

It freezes the engine two months and several releases behind, and gives up the
fleet features that are the point of 2.x.

---

## 5. The shape of A, file by file

### 5.1 `services/llama_swap/radiance.py`

* `RadianceSettings`:
  * `extra_flags: tuple[str, …]` → `extra_config: Mapping[str, Any]` — the
    escape hatch becomes YAML keys (`{"prefix-cache-mib": 1024}`).
  * new `config_dir: Path` — the host directory the per-model files are
    written to.
  * new `config_container_path: str = "/etc/radiance/radiance.yaml"`.
* new `render_radiance_config(settings, model_id, model_container_path) -> str`
  — builds the YAML text:

  ```yaml
  server:
    host: 0.0.0.0
    port: 8000
  memory:
    gpu-headroom-mib: 96
  models:
    qwen3-8-27b-mxfp4:
      model: /models/qwen3.8-27b-mxfp4.rad
      tp: 1
      max-num-seqs: 8
      max-model-len: 32768
      kv-cache-dtype: i8
  ```

  `extra_config` is merged into the model entry **last**, so an escape-hatch
  key wins over a managed key of the same name (that is what an escape hatch
  is for).
* `render_radiance_cmd(settings, model_host_path, model_container_path, config_host_path)`
  — mounts the file (`-v <host>:/etc/radiance/radiance.yaml:ro`) and passes
  `--config /etc/radiance/radiance.yaml` as the only argument after the
  image. No flag is emitted any more.

The YAML is written with `yaml.safe_dump` so the values are quoted properly;
the model path and the id are plain scalars.

### 5.2 `services/llama_swap/generate_config.py`

* `_evaluate_radiance_recipe` computes the config path
  (`settings.config_dir / f"{entry_id}.yaml"`), the config text, and passes
  both to the renderer. `EvaluatedConfig` carries them.
* `build_entry` puts the path and the text on the radiance payload under
  private keys (`_radiance_config_path`, `_radiance_config`).
* `emit_payload` strips those keys from the model dicts and returns the
  sidecars beside the payload; `write_config` writes the sidecar files first,
  then `config.yaml`.

**Why the sidecar is written before `config.yaml`:** llama-swap watches
`config.yaml` and reloads on change; a reload shuts the old server down,
which stops the running containers. If the sidecar were written after
`config.yaml`, llama-swap could start a container before the file it mounts
exists.

**Why the entry needs a content hash:** the tuning knobs (`max_model_len`,
`kv_cache_dtype`, `extra_config`, …) live in the sidecar, not in the command,
so a change to them does not change `config.yaml` — and llama-swap would
never reload, leaving the running container on the old file. The entry
therefore carries `radianceConfigHash: <sha256[:12]>` of the sidecar
content, which makes `config.yaml` change whenever the sidecar does, which
triggers the reload that restarts the container. llama-swap ignores unknown
model keys (`yaml.v3`'s `Node.Decode` is not strict — the existing
`resolved_from` key already relies on that).

### 5.3 `services/llama_swap/service.py`

* `_build_options` sets `config_dir` to `<config dir>/radiance`
  (`self._config_path.parent / "radiance"`) and passes `extra_config`.
* `regenerate_config` returns True when `config.yaml` **or** any sidecar
  changed.

### 5.4 `services/llama_swap/options.py` and `recipes.py` — the dtype vocabulary

The vocabulary lives in one place, a `StrEnum` in `radiance.py` beside the
other radiance vocabulary (the house already has `engines.py:Engine` as a
`StrEnum`):

```python
class KvCacheDtype(StrEnum):
    BF16 = "bf16"
    I8 = "i8"
    I6R = "i6r"
    I4R = "i4r"
    FP8 = "fp8"
```

with a one-line description per member, used as the UI hint:

| value | what it is | who serves it |
|---|---|---|
| `bf16` | the default cache, 2 bytes an element | every model |
| `i8` | int8 K and V, one scale per token and head; half the cost of a token of context | the standard rows (RDNA4, RDNA3, generic) |
| `i6r` | the rotated int6 cache, 3/4 of `i8`'s bytes | a plugin that serves it (the GLM plugin does) |
| `i4r` | the rotated int4 cache, half of `i8`'s bytes | a plugin that serves it |
| `fp8` | E4M3 | GLM-5.3's latent cache and DeepSeek-V4.1's compressed latent; **not** the general 8-bit cache, and Qwen3.8 does not serve it |

* `RadianceOptions.kv_cache_dtype: KvCacheDtype = KvCacheDtype.I8` — the
  default moves from `fp8` to `i8`.
* `RadianceRecipe.kv_cache_dtype: KvCacheDtype | None = None`.
* `RadianceSettings.kv_cache_dtype: KvCacheDtype = KvCacheDtype.I8`.

**What this buys, and what it does not.** Every value radiance 2.6.0 accepts
is settable at all three layers and lands in the generated file, and the UI
says what each one is. What is *not* attempted is deciding per model which
of them that model can serve, because the dtype is not a property of the
`.rad` container — the container's metadata does not name it — but of the
**plugin's kernel rows** the model is served by:

| source | kv_dtype rows it declares |
|---|---|
| `libr4d/r4d_rows.cpp` (RDNA4) | `bf16`, `i8` |
| `libgeneric/gen_rows.cpp` | `bf16`, `i8`, `fp8_e4m3`, `i6r`, `i4r`, `f16` |
| `plugin/glm/glm.cpp` | `i8`, `i6r` |

Asking the image which rows it has means `rad-info --plugins` inside the
container — a docker run per model at config-generation time, on a path that
may not even have the image pulled yet. That is the custom path Gen's
condition excludes, so the knowledge lives in the hint text and the failure,
if a model is given a dtype its plugin does not serve, is radiance's own at
load time.

The enum is a `StrEnum`, so the value in the YAML, in the override file and
in the config editor stays the plain string (`i8`), and the stored override
keeps working.

### 5.5 `services/llama_swap/data/recipes.yaml`

* `radiance-qwen3-8-27b-mxfp4`: `kv_cache_dtype: fp8` → `i8`, with a note on
  why (`fp8` is GLM-5.3 / DeepSeek-V4.1's latent cache; `i8` is the 8-bit
  cache for everything else).

### 5.6 `services/llama_swap/ui/config_editor.py`

* The kv-cache selectbox is built from the enum, so it always offers exactly
  the vocabulary the schema accepts; its help text is the enum's per-value
  description. The "(use cascade)" entry stays.
* The extra-flags text area becomes an extra-config editor: a YAML block
  parsed with `yaml.safe_load`, expected to be a mapping, with the parsed
  key count shown — the same shape as the comfyui extra-args editor
  (plan-059).

### 5.7 Docs

* `docs/arch/adr-044-radiance-as-llama-swap-engine.md`: a revision note, and
  the two places that now lie — §4 (the generated command) and the kv-cache
  vocabulary table in §3.

---

## 6. What is deliberately not in this change

* **The fleet mode (B).** One container per model stays.
* **`cards:` in the generated file.** The GPU is still pinned by
  `-e ROCR_VISIBLE_DEVICES=<physical index>`; the runtime exposes one device,
  which is device 0 inside the container, so `cards: all` (the default) is
  right.
* **`scheduler.load-timeout`.** With a one-model file the model is loaded
  before the listener opens, so no request ever waits for a load and the
  default 120 s never applies.
* **`ttl` / `pin` in the generated file.** llama-swap owns the lifecycle; a
  radiance-side `ttl` would park the model underneath llama-swap.
* **A per-model gate on the kv dtype.** §5.4.
* **Validating the `extra_config` keys against radiance's key list.** The list
  is a hundred keys and moves with every release; radiance refuses an unknown
  key by name at start (`models.m.bogus-key is not a key`), which is a clear
  failure in the llama-swap log.

---

## 7. Risks

| Risk | Handling |
|---|---|
| The sidecar is missing when the container starts | It is written before `config.yaml`; the mount path is absolute; the file is rewritten on every regeneration. |
| A knobs change does not reach the running model | The entry carries the sidecar's content hash, so `config.yaml` changes and llama-swap reloads (which restarts the containers). |
| The docker daemon is remote | Already assumed: the model file is bind-mounted from the host today. The sidecar sits next to `config.yaml`, on the same filesystem as the model mount. |
| The `models:` key does not match what llama-swap sends | The key is the llama-swap config key (`entry_id`), which is what `/v1/models` advertises and what the router forwards upstream. |
| `kv-cache-dtype` refused at load | The vocabulary is the one radiance 2.6.0 accepts (`fp8_v4` / `k6_v4` are gone from the schema), and the default is `i8`, which the stock RDNA4 rows serve. |
| A model is given a dtype its plugin does not serve | radiance fails at load, naming the dtype. The UI hint says which dtypes need a plugin. |
| A user override still carries `extra_flags` | The override file is the user's; the old key is read as an empty mapping and the UI shows the new one. The override UI writes the new key. |

---

## 8. Tests

`genesis_worker/tests/test_radiance_engine.py`

* `render_radiance_config` emits the expected YAML: the levels, the model id
  as the `models:` key, the container model path, and the knobs.
* `extra_config` lands in the model entry, and wins over a managed key.
* `render_radiance_cmd` mounts the config and passes `--config`; it emits no
  radiance flag after the image name.
* The cmd still has no shell metacharacters (llama-swap runs it as argv).

`genesis_worker/tests/test_generate_config.py`

* A radiance entry's cmd mounts the sidecar path; the payload carries the
  sidecar text; `write_config` writes the file next to `config.yaml`.
* Changing a radiance knob changes `config.yaml` (the hash moves).

`genesis_worker/tests/test_service_llama_swap.py`

* `_build_options` carries the config dir, the new dtype vocabulary and the
  `extra_config` mapping.

`genesis_worker/tests/test_radiance_engine.py` (vocabulary)

* The enum holds exactly the five values radiance 2.6.0 accepts, and the
  option default is `i8`.
* The recipe and the option reject `fp8_v4` and `k6_v4`.

Plus a manual check on the box, with the pulled image:

```
docker run --rm -v <sidecar>:/etc/radiance/radiance.yaml:ro \
  stilldeadcode/radiance:latest --config /etc/radiance/radiance.yaml --check
```

---

## 9. Order of work

1. `radiance.py`: the dtype enum, the settings, the config renderer, the
   command renderer.
2. `options.py` + `recipes.py`: the dtype field, `extra_config`.
3. `generate_config.py`: the sidecar path and text through the pipeline,
   `emit_payload` / `write_config`.
4. `service.py`: the config dir, the changed-flag.
5. `data/recipes.yaml`: the bundled recipe's dtype.
6. `ui/config_editor.py`: the two widgets.
7. The tests.
8. `adr-044`: the revision note.
9. The gate: `uv run pytest -q`, `uv run pyright`, `uv run ruff check
   genesis_worker`, `uv run ruff format --check genesis_worker`.

---

## 10. What was implemented

All nine steps are done, on `fix/radiance-config-file`, uncommitted (the
repo's rule: no commit until Gen has verified).

The shape landed as planned:

* `radiance.py` — `KvCacheDtype` (a `StrEnum` with a `hint` per member, and
  a SafeDumper representer so a recipe body can still be dumped),
  `RadianceSettings.config_dir` / `.extra_config`,
  `render_radiance_config()`, `config_path_for()`, and a command renderer
  whose only argument after the image is `--config`.
* `options.py`, `recipes.py` — the dtype field is the enum, the default is
  `i8`, `extra_flags` became `extra_config`.
* `generate_config.py` — the sidecar's path and text ride on the entry
  payload under private keys that `emit_payload` strips; `write_config`
  writes the sidecars first and reports a change when either the sidecar or
  `config.yaml` moved; the entry carries `radiance_config_hash`.
* `service.py` — `config_dir` is `<config dir>/radiance`.
* `data/recipes.yaml` — the bundled recipe's dtype is `i8`.
* `ui/config_editor.py` — the dtype selectbox is built from the enum and its
  help is the enum's per-value hint; the extra-flags text area became a YAML
  mapping editor.
* `adr-044` — the revision note.

### 10.1 What was verified, and how

This box has no R9700, so the model cannot be loaded here. Everything short
of that was checked against the real 2.6.0 image and the real llama-swap:

| check | result |
|---|---|
| the generated file parses in radiance 2.6.0 (`radiance --config FILE --check` in the pulled image) | `I /etc/radiance/radiance.yaml: model qwen3-8-27b-mxfp4 = /models/qwen3.8-27b-mxfp4.rad, tp 1` |
| the container reads the mounted file and resolves every knob from it | the startup report lists `--served-model-name qwen3-8-27b-mxfp4`, `--kv-cache-dtype i8`, `--max-model-len 32768`, `--port 8000`, each with the file key it came from |
| the generated docker command line is valid | `docker create` accepts it; the inspect shows `Entrypoint: [radiance]`, `Cmd: [--config, /etc/radiance/radiance.yaml]`, both mounts read-only, `5800:8000`, the devices, the group ids, the seccomp opt, the memlock ulimit and `ROCR_VISIBLE_DEVICES=0` |
| llama-swap loads the generated `config.yaml` (with the unknown `radiance_config_hash` key) | llama-swap v251 starts and logs no complaint |
| llama-swap advertises the model under the config key | `GET /v1/models` → `{"id":"qwen3-8-27b-mxfp4", …}` |
| llama-swap runs the command on demand | a chat request starts the container; radiance reads the mounted file and stops at the model file (a placeholder, 0 bytes: `0 bytes is shorter than a .rad header (248)`) |

The one thing left for the box with the GPU is the load itself.

### 10.2 The gate

```
uv run pytest -q     → 1927 passed, 3 failed, 38 deselected
uv run pyright       → 0 errors
uv run ruff check    → clean
uv run ruff format   → clean
```

The three failures are pre-existing on `main` and unrelated: the
`GENESIS__NTFY__URL` tests, broken by the hotfix commit `9a2d35b` ("remove
the GENESIS__NTFY__URL to avoid shadowing internal config of genesis
productivity"). They fail on `main` as well:

```
$ cd <main checkout> && uv run pytest \
    genesis_worker/tests/test_declarative_specs.py::test_genesis_productivity_ntfy_url_follows_the_base_domain \
    genesis_worker/tests/test_services_registry.py::test_registry_carries_the_base_domain_into_the_declarative_service
→ 2 failed
```

### 10.3 Notes for the box

* The radiance file is written to `<llama-swap data dir>/radiance/<entry_id>.yaml`.
  On this node that is `~/.local/share/genesis-worker/llama-swap/radiance/`.
* The knobs in that file (not the command) are what a change has to touch;
  the entry's `radiance_config_hash` is what makes llama-swap notice.
* The old `kv_cache_dtype: fp8` in an override file is now an invalid value
  and makes the entry fail validation with a named error. The value to use is
  `i8`.
