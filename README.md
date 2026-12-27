# my-agent-backend

A toolkit for managing GGUF models behind [llama-swap](https://github.com/mostlygeek/llama-swap) on a single Linux + NVIDIA box.

## Status

**Work in progress.** Works on my setup; expect rough edges. APIs and file layout will change.

## Services

| Service | Purpose | Backend |
|---|---|---|
| `llama_swap` | LLM serving via llama-swap | tmux + native binary |
| `cptr` | Open WebUI Computer | uv-installed Python tool |
| `comfyui` | Image/video generation via ComfyUI | Docker container |

## llama-swap installables

The llama-swap service builds its installables from declarative records. The five
built-ins (the llama-swap proxy plus the CPU, Vulkan, and CUDA llama-server
images, and the Radiance container image) ship as seed records in
`genesis_worker/services/llama_swap/data/installables.yaml`. The Binaries page
lets you add, edit, enable, disable, or remove any record, including the
built-ins.

The llama-server records are the official `ghcr.io/ggml-org/llama.cpp` images:
the config generator runs the image as a container, mounts the model files
read-only, binds the model's published port to `127.0.0.1`, and stops the
container on unload. A per-model `binary` override still renders that model as
a host binary — for the forks we track — in the same config file.

Radiance `.rad` models are served through llama-swap as a second engine kind.
The config generator starts the installed Radiance container on demand, mounts
the model file and a generated Radiance config file, and applies the
radiance-specific recipe or per-model override knobs (tensor parallelism,
context bound, KV-cache dtype, and GPU headroom). Radiance takes its settings
from that YAML file and from nothing else — it refuses every other command-line
argument — so the file is written beside `config.yaml` and mounted read-only at
`/etc/radiance/radiance.yaml`.

A GitHub release record uses a repository, an asset-name glob, and the binary
name to expect in the extracted archive. A Docker image record uses a registry
image and an optional tag glob. User records are stored per node in
`<config_dir>/services/llama_swap.overrides.json` and override a bundled seed
with the same name. Adding a GitHub record reads release metadata only; the
asset is not downloaded until installation.

The llama-server records carry a `tag_pattern` (a comma-separated list of
globs, any match wins) and a `default_tag`. The floating tag (`server`,
`server-cuda`, `server-vulkan`) tracks the latest upstream build; the
pinned tags (`server-b4740`, …) name a specific build. The Binaries page's
tag picker lists both. A pinned tag older than the flag set the generator
emits refuses to start, and the failure is loud: the container exits at
start and the flag is named in the log.

## ComfyUI service

ComfyUI runs as a Docker container (`ghcr.io/genesis-scaffolding/comfyui-cuda`). The service pulls the image, manages the container lifecycle, and bridges files between the source-organised model vault and ComfyUI's role-organised model directory.

### Image source

Two variants, one per GPU vendor: `comfyui-cuda` and `comfyui-rocm`. The
active variant is chosen on the Status page.

- Default CUDA image: `ghcr.io/genesis-scaffolding/comfyui-cuda:v0.43.0-cuda-13.0-amd64`.
- Default ROCm image: `ghcr.io/genesis-scaffolding/comfyui-rocm:latest-rocm-7.14-amd64`.
- Override the tag via `GENESIS_SERVICES__COMFYUI__IMAGE_TAG=...` or
  `GENESIS_SERVICES__COMFYUI__ROCM_IMAGE_TAG=...` in `.env`.
- The Image page lists every tag from the registry; pick a tag, click
  Install. The choice is persisted to the per-service sidecar, so the
  container runs the tag you picked.
- When the registry is unreachable the page falls back to the tags named
  in the image repo's GitHub releases, and to the last known list if that
  fails too.

### Networking

- Default listen port: `8188` (ComfyUI's own default).
- Override via `GENESIS_SERVICES__COMFYUI__LISTEN_PORT=...`.

### Bind mounts

The container expects persistent state across restarts. Six bind mounts are configured:

| Host path | Container path | Purpose |
|---|---|---|
| `<vault>/comfyui/` | `/opt/comfyui/app/models` | Symlink-managed model files |
| `<data_dir>/comfyui/data/python/` | `/opt/comfyui/python` | Python venv (slow to rebuild) |
| `<data_dir>/comfyui/data/custom_nodes/` | `/opt/comfyui/app/custom_nodes` | ComfyUI-Manager-installed nodes |
| `<data_dir>/comfyui/data/input/` | `/opt/comfyui/app/input` | Input images |
| `<data_dir>/comfyui/data/output/` | `/opt/comfyui/app/output` | Output images |
| `<data_dir>/comfyui/data/profiles/` | `/opt/comfyui/app/user` | Workflows and Manager config |

`<vault>` is `settings.paths.resolved_vault_path`; `<data_dir>` is XDG `~/.local/share/genesis-worker/`. All six paths are overridable via `GENESIS_SERVICES__COMFYUI__DATA_*_DIR=...` settings.

### Bridging the model vault

ComfyUI reads `models/<role>/<file>` (e.g. `models/checkpoints/sd_xl.safetensors`). The vault is organised by source (e.g. `huggingface/hub/models--org--repo/snapshots/<sha>/<file>`). The service bridges the two via a user-managed `model_symlink.yaml`:

```yaml
version: 1
symlinks:
  - source: huggingface
    entry: "Qwen/Qwen-Image"
    piece: qwen_image_bf16.safetensors
    target_subdir: diffusion_models
  - source: huggingface
    entry: "Wan-AI/Wan2.1-T2V-14B"
    piece: wan2.1_vae.safetensors
    target_subdir: vae
```

The Models page in the dashboard lets you pick catalog entries and pieces and assign ComfyUI roles (checkpoints, loras, vae, controlnet, ...) to each. Symlinks live at `<vault>/comfyui/<role>/<basename>`; ComfyUI reads them transparently because bind-mounts follow host symlinks.

### GPU requirement

The image is CUDA-only. The service probes `nvidia-smi -L` at construction. When `gpu_required=true` (the default) and no NVIDIA GPU is detected, install and Start buttons are disabled with a clear message. Override via `GENESIS_SERVICES__COMFYUI__GPU_REQUIRED=false` for testing without a GPU.

### PUID/PGID

The container runs as `PUID:1000 PGID:1000` by default. The service auto-derives these from `id -u`/`id -g` so the container matches the host user. Override via `GENESIS_SERVICES__COMFYUI__PUID=...` and `GENESIS_SERVICES__COMFYUI__PGID=...` for multi-user hosts.

### Symlink gotchas

- **Ownership.** If the symlinked HF blobs are owned by a UID different from `PUID`, ComfyUI inside the container cannot read them. Auto-derived PUID/PGID matches the host user; check before override.
- **Stale symlinks.** When `worker.delete_model(source, name)` removes HF cache files, the symlinks dangle. Use the Models page's "Prune dangling" button to clean up.
- **Snapshot rotation.** The yaml stores catalog-relative identity (`source`, `entry`, `piece` filename), not resolved blob paths. HF snapshot rotations that keep the filename intact don't break symlinks.
- **Cross-filesystem traversal.** Symlinks crossing mount points (e.g. vault on one disk, files on another) work but may be slow on networked filesystems.

## Backups

The worker can archive the node's service data, configuration and state into one
rotated archive per run, and restore it. ADR-050.

- **Where:** the Settings page → the **Backup** section. It shows the archive
  list, the effective settings, and the actions (back up now, download, restore,
  restore from a file).
- **What is archived:** every enabled service's `data/<slug>`,
  `config/<slug>`, `config/services/<name>.overrides.json` and `state/<slug>`
  directories. The scope is derived from the service registry — no spec change.
  The worker's own node-level state files (`enabled_services.yaml`,
  `port_allocations.yaml`, `catalog.json`) are deliberately not archived.
- **The cost:** every running service is stopped while the archive is built and
  restarted in batches afterwards. A backup is not zero-downtime.
- **Ownership:** the worker creates every service's bind-mount directories, as the
  host user, before the container starts — the Docker daemon would create them as
  root. A path the worker still cannot read is **skipped and reported**, never
  fatal: the archive is published, the report names the gap, and the Settings
  page's ownership table names the owner, the mode and the `chown` line that fixes
  it.
- **Settings:** `GENESIS_BACKUP__KEEP` (7), `GENESIS_BACKUP__RESTART_BATCH` (2),
  `GENESIS_BACKUP__STOP_TIMEOUT_S` (30) and `GENESIS_PATHS__BACKUP_PATH` ride the
  override layer; the list-shaped knobs (which services, which extra paths, which
  excludes) live in `<config_dir>/backup.json`. The built-in excludes
  (`**/installs/**`, `**/cache/**`, `**/*.log`, `**/ml-cache/**`) always apply —
  the operator's patterns are added to them.
- **API:** `GET /v1/backups`, `GET /v1/backups/archives`,
  `GET /v1/backups/archives/{name}/download`, `POST /v1/backups`,
  `POST /v1/backups/restore`, `POST /v1/backups/restore/upload` and
  `GET /v1/backups/jobs/{job_id}`. The contract is frozen in
  [docs/notes/node-backup-contract.md](docs/notes/node-backup-contract.md).

The archives hold secrets (the vaultwarden admin token, the paperless database
password): the directory is `0700`, every archive is `0600`, and a downloaded
archive is a credential.

## What it does

Walks a local models directory, builds a YAML catalog, and uses a small recipe file to generate a llama-swap config. Adding a new model usually means dropping the GGUF on disk and adding a few lines to `recipes.yaml`.

| File | Role |
|---|---|
| `bin/catalog.py` | scans `<MODELS_ROOT>/huggingface/hub/` and `<MODELS_ROOT>/lmstudio/models/`, emits `MODEL_CATALOG.yaml` and `MODEL_CATALOG.md` |
| `bin/hf-model.py` | interactively selects GGUF quantizations and auxiliary files from a Hugging Face repository, then downloads them into the HF cache |
| `bin/pi-models.py` | generates a pi-agent `models.json` from `config.yaml` |
| `bin/build-config.py` | reads the catalog + `recipes.yaml`, writes `config.yaml` (one llama-swap entry per model) |
| `recipes.yaml` | curated family-level profiles (sampling recipe, chat template, MTP, resource knobs) |
| `bin/up` | wraps `llama-swap` in a tmux session, watches `config.yaml` |
| `bin/bonsai-server` | direct `llama-server` invocation for Bonsai (debugging without llama-swap) |
| `Makefile` | orchestrates the above |

## Quick start

```sh
# 1. Clone the llama.cpp forks into vendor/
git clone https://github.com/ggerganov/llama.cpp.git vendor/llama.cpp
git clone https://github.com/PrismML-Eng/llama.cpp.git vendor/prism-llama.cpp

# 2. Build them with CUDA
cmake -B vendor/llama.cpp/build -DGGML_CUDA=ON
cmake --build vendor/llama.cpp/build -j
cmake -B vendor/prism-llama.cpp/build -DGGML_CUDA=ON
cmake --build vendor/prism-llama.cpp/build -j

# 3. Point at your models dir
cp .env.example .env
$EDITOR .env       # set MODELS_ROOT=/path/to/your/models

# 4. Build catalog + config (writes config.yaml directly)
make all

# 5. Start llama-swap
make up
```

`make up` boots llama-swap in a tmux session named `swap`, listening on `0.0.0.0:8080` by default. Override with `LISTEN=127.0.0.1:8080 make up`.

## Adding a model from Hugging Face

For an interactive workflow, use the repository ID from the Hugging Face URL:

```sh
make install-model REPO=unsloth/Qwen3.5-9B-MTP-GGUF
```

The wizard lists the repository's GGUF quantizations, groups split model files,
identifies auxiliary files such as `mmproj` and MTP drafts, and lets you select
one main quantization plus optional auxiliary files. It runs `hf download
--dry-run` before asking for confirmation, then downloads the selected files into
`<MODELS_ROOT>/huggingface/hub/`.

After a successful download, the target regenerates the catalog and llama-swap
configuration. Start or reload llama-swap with:

```sh
make up
```

The wizard can also be run directly without regenerating the catalog/config:

```sh
./bin/hf-model.py --dry-run --root /path/to/models ORG/REPOSITORY
```

The first run uses `uv` to create a cached, isolated environment for the
script's declared `huggingface_hub` dependency. The actual file transfer is
performed by `uvx hf download`, so no system Python installation is required.

## Generating a pi-agent `models.json`

`pi` (the agent in this repository) reads `~/.pi/agent/models.json` to know
which models are available. The `bin/pi-models.py` script derives that file
from this project's `config.yaml`, so the model list stays in sync with
llama-swap. The provider is named after the local hostname (for example
`archdesktop` on this machine).

The three pi targets cover different scopes:

```sh
make pi-print         # print the JSON to stdout (no files written)
make pi-models.json   # write pi-models.json in the project root
make pi-install       # write pi-models.json and copy to ~/.pi/agent/models.json
```

All three accept `BASE=url` to override the provider `baseUrl` (for example
when sharing the file with a pi instance on another machine). Resolution
order for the base URL is:

1. `--base-url` / `make BASE=...`
2. `PI_BASE_URL` environment variable
3. `LLAMA_BASE_URL` environment variable
4. `http://127.0.0.1:8080/v1`

The reasoning flag is `false` only when the entry id contains `instruct` or
the recipe explicitly disables thinking via `--chat-template-kwargs
'{"enable_thinking":false}'`. Guardrail-removed variants (such as those with
`heretic` in the name) remain `reasoning: true`.

`pi-models.json` is gitignored; it is a build artifact, not a source file.

### Hot-reload safety

`bin/build-config.py`, `bin/catalog.py`, and `bin/pi-models.py` all compare
their new content against the existing file before writing. When the output
is byte-identical to what's on disk, the write is skipped and the mtime is
preserved. This keeps llama-swap's `-watch-config` from reloading the model
registry (and killing any in-flight request) on a no-op rebuild, so you can
safely run `make pi-print` or `make pi-install` while a model is loaded.

## Adding a new model manually

1. Drop the GGUF under `<MODELS_ROOT>/huggingface/hub/` (HF cache layout) or `<MODELS_ROOT>/lmstudio/models/<publisher>/<model>/` (LM Studio layout)
2. `make catalog` — re-scan
3. If the model matches an existing `match:` keyword in `recipes.yaml`, you're done
4. Otherwise add a recipe:

   ```yaml
   mynewmodel:
     match: "mynewmodel"
     sampling: {temp: 0.7, top_p: 0.95, top_k: 20}
   ```

5. `make config && make up`

Unknown keywords fall back to the `default` recipe (generic sampling, 128k ctx floor, parallel=1), so unconfigured models still get a working entry.

## Recipes

Each recipe describes one family of models. `match:` is a substring keyword against the model name (case-insensitive; hyphens, underscores, dots ignored). Resolution order:

| Source | Priority |
|---|---|
| `recipe.binary` | highest (per-family override) |
| CLI `--binary` | next (per-invocation override) |
| `default.binary` | next (committed global default) |
| `DEFAULT_BINARY_REL` | lowest (hardcoded fallback) |

Recipes with the **same** `match` keyword emit one llama-swap entry per recipe (siblings). For example, `qwen3.6-thinking` and `qwen3.6-instruct` both match anything with `qwen3.6` in the name, so each Qwen3.6 model produces two entries: one with thinking traces preserved, one with thinking disabled.

Recipes where one `match` is a strict substring of another are **shadowed** — the longer (more specific) keyword wins.

## Architecture notes

- The **PrismML fork** (`vendor/prism-llama.cpp`) is only required for the Bonsai 27B Q2_0 model, which uses a ternary quantization with custom kernels. Everything else uses stock `vendor/llama.cpp`.
- llama.cpp's `--fit` handles context-size selection and MoE expert offload automatically, so the generator doesn't set `-c` or `--n-cpu-moe`.
- KV cache quantization (`-ctk q8_0 -ctv q8_0`) and mmproj offload (`--no-mmproj-offload`) trigger automatically above 25 GB weight size (configurable in `bin/build-config.py`).
- Image-gen and adapter models are filtered out of the catalog (no GGUF, or no weights).
- `make` reads `MODELS_ROOT` from `.env` (gitignored). Override per-call: `make ROOT=/path`.

## Known issues

- **Docker containers unreachable from Tailscale peers**: if you can reach a service from the host or LAN but it times out from another Tailscale device (phone, second machine), ufw-docker's anti-spoofing rules are blocking traffic. Run `sudo ./scripts/tailscale-docker-fix.sh install`. See [docs/tailscale-docker.md](docs/tailscale-docker.md) for the full story.

## Layout

```
my-agent-backend/
├── Makefile
├── README.md
├── .env.example
├── .gitignore
├── MODEL_CATALOG.{yaml,md}        generated by make catalog
├── recipes.yaml                   edit me
├── config.yaml                   generated by make config, used by bin/up
├── bin/
│   ├── catalog.py
│   ├── build-config.py
│   ├── hf-model.py
│   ├── pi-models.py
│   ├── up
│   └── bonsai-server
└── vendor/                        clone llama.cpp forks here (gitignored)
```