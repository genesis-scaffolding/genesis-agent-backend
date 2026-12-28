"""The llama-server engine module.

llama-server serves GGUF models. Its knob vocabulary is llama-server's
own: the KV cache is a quant flag (``q8_0`` / ``q4_0``), not a dtype
name, and the binary path is an escape hatch for the forks we track.
The module renders the command line: the core never names a quant flag.

Two deployments, one engine. The **binary** deployment runs a
host-installed ``llama-server``; the **container** deployment runs the
official ``ghcr.io/ggml-org/llama.cpp`` image. The deployment follows
from the acquisition kind of the record the option resolved to, and the
explicit ``binary`` knob wins for its model: an operator with their own
build gets a host binary for that model in a config file that also
holds containers.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ....contracts import ComputeDevice
from ....utils.gpu_docker import nvidia_gpu_args, vulkan_gpu_args
from .base import (
    AgentModelInfo,
    Deployment,
    DetectedFileSet,
    EngineCommand,
    EngineIdentity,
    EngineModule,
    EngineRenderRequest,
    ModelLink,
)
from .knobs import EngineKnob, EngineKnobSpec, FieldSource

# The KV cache types llama-server's ``-ctk`` / ``-ctv`` flags accept.
KV_CACHE_TYPES = ("q8_0", "q4_0")

# Resource policy thresholds (bytes). When a model's weight size exceeds
# one of these, the corresponding VRAM-saver flag is added. These are
# machine-dependent (would change if you swapped GPUs), not model-
# dependent, so they live in code rather than in recipes.yaml.
DEFAULT_KV_QUANT_OVER = 25_000_000_000  # add -ctk q8_0 -ctv q8_0 above this
DEFAULT_MMPROJ_OFFLOAD_OVER = 25_000_000_000  # add --no-mmproj-offload above this

# Where a recipe's relative chat-template path resolves: the plugin's
# bundled data directory, beside the recipes file itself.
DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# Flags always injected into every generated llama-server cmd. These are the
# service-level "contract" flags: ``--port ${PORT}`` / ``--host 127.0.0.1``
# are structural (llama-swap assigns the port, the proxy binds localhost),
# and the runtime-tuning pair below is the multi-user memory policy.
#
# ``--ctx-checkpoints 4`` keeps a small set of tail context checkpoints for
# drift-restore while bounding the per-checkpoint partial-state cost (the
# stock default of 32 overflows the cache budget for long sessions).
# ``--cache-ram 16384`` (16 GiB) is the idle-slot prompt-cache budget that
# lets a full-length session's KV actually fit in RAM instead of being
# dropped (see the 2026-10-19 llama-swap KV-cache clobbering investigation).
# Operators can override the whole set per machine via the status page
# (``hardcoded_flags`` option) without touching code.
DEFAULT_HARDCODED_FLAGS: tuple[str, ...] = (
    "--kv-unified",
    "--jinja",
    "-fa on",
    "--ctx-checkpoints 4",
    "--cache-ram 16384",
    "--port ${PORT}",
    "--host 127.0.0.1",
)

_SAMPLING_FLAGS: dict[str, str] = {
    "temp": "--temp",
    "top_p": "--top-p",
    "top_k": "--top-k",
    "min_p": "--min-p",
    "presence_penalty": "--presence-penalty",
    "repeat_penalty": "--repeat-penalty",
}

# --- the container deployment ---------------------------------------------
# The image's own port and host: the upstream image sets
# ``LLAMA_ARG_PORT=8080`` / ``LLAMA_ARG_HOST=0.0.0.0`` and declares a
# HEALTHCHECK against ``http://localhost:8080/health``. The host port is
# llama-swap's ``${PORT}``; the published port is bound to loopback, so
# a model's port is not exposed on every interface of the node.
CONTAINER_PORT = 8080
CONTAINER_HOST = "0.0.0.0"

# Where the mounted files live inside the container.
CONTAINER_MODEL_DIR = "/models/model"
CONTAINER_MMPROJ_DIR = "/models/mmproj"
CONTAINER_DRAFT_DIR = "/models/draft"
CONTAINER_TEMPLATE_DIR = "/models/template"

# The endpoint the image's health check probes.
HEALTH_ENDPOINT = "/health"

# How long the container gets to shut down cleanly before docker kills it.
STOP_GRACE_S = 30

# How long an unload may take before llama-swap forces it.
UNLOAD_TIMEOUT_S = 60


@dataclass(frozen=True)
class ContainerFile:
    """One host file mounted into the container, read-only."""

    host_path: str
    container_path: str


def env_for(backend: str | None, device: ComputeDevice | None) -> tuple[str, ...]:
    """The env entries that pin the runtime to the device, if any.

    Delegates to :meth:`ComputeDevice.env_entry` — each device owns its
    own variant/env-var mapping, so the engine never names an env var.
    """
    if backend is None or device is None:
        return ()
    entry = device.env_entry(backend)
    return (entry,) if entry is not None else ()


def resolve_template_file(path: str) -> str:
    """A relative chat-template path resolves from the bundled recipes directory."""
    candidate = Path(path)
    if candidate.is_absolute():
        return str(candidate)
    return str((DATA_DIR / candidate).resolve())


class LlamaServerEngine(EngineModule):
    """The llama-server engine: GGUF models served by llama-server."""

    engine_type = "llama-server"
    model_kinds = ("gguf",)

    def knob_spec(self) -> EngineKnobSpec:
        return EngineKnobSpec(
            knobs=(
                EngineKnob(
                    name="binary",
                    label="Binary",
                    kind="path",
                    per_model=True,
                    cascades_to_default=False,
                    help="An explicit llama-server binary path. Overrides the installed variant.",
                ),
                EngineKnob(
                    name="kv_cache",
                    label="KV cache",
                    kind="select",
                    vocabulary=KV_CACHE_TYPES,
                    hints={
                        "q8_0": "8-bit KV cache. The default for models that fit.",
                        "q4_0": "4-bit KV cache. Half the memory of q8_0, more quantisation loss.",
                    },
                    help="The KV cache type (-ctk / -ctv).",
                ),
                EngineKnob(
                    name="mmproj_offload",
                    label="mmproj offload",
                    kind="bool",
                    help="Keep the vision projector on the GPU (--no-mmproj-offload).",
                ),
                EngineKnob(
                    name="ctx_min",
                    label="Fit context",
                    kind="int",
                    minimum=0,
                    help="The context floor llama-server fits the model to (--fit-ctx).",
                ),
                EngineKnob(
                    name="ctx_size",
                    label="Context size",
                    kind="int",
                    minimum=0,
                    help="The context window (-c).",
                ),
                EngineKnob(
                    name="parallel",
                    label="Parallel slots",
                    kind="int",
                    minimum=1,
                    help="How many slots serve requests at once (--parallel).",
                ),
                EngineKnob(
                    name="spec",
                    label="Draft spec",
                    kind="model",
                    fields=(
                        EngineKnob(name="type", label="Type", kind="str"),
                        EngineKnob(name="n_max", label="Drafts", kind="int", minimum=1),
                        EngineKnob(
                            name="p_min",
                            label="Acceptance",
                            kind="float",
                            minimum=0.0,
                            maximum=1.0,
                        ),
                    ),
                    cascades_to_default=False,
                    help="The speculative decoding spec (--spec-type draft-mtp).",
                ),
                EngineKnob(
                    name="sampling",
                    label="Sampling",
                    kind="mapping",
                    cascades_to_default=False,
                    help="The sampling flags (--temp, --top-p, --top-k, ...).",
                ),
                EngineKnob(
                    name="chat_template_file",
                    label="Chat template",
                    kind="str",
                    help="A chat template file to serve with the model.",
                ),
                EngineKnob(
                    name="chat_template_kwargs",
                    label="Chat template kwargs",
                    kind="mapping",
                    cascades_to_default=False,
                    help="The kwargs passed to the chat template.",
                ),
                EngineKnob(
                    name="reasoning_budget",
                    label="Reasoning budget",
                    kind="int",
                    minimum=0,
                    help="The reasoning token budget (--reasoning-budget).",
                ),
                EngineKnob(
                    name="reasoning_budget_message",
                    label="Reasoning budget message",
                    kind="str",
                    help="The message appended when the reasoning budget is exhausted.",
                ),
                EngineKnob(
                    name="extra_flags",
                    label="Extra flags",
                    kind="list",
                    help="Flags appended to the command verbatim.",
                ),
            )
        )

    def computed_knobs(self, request: EngineRenderRequest) -> Mapping[str, Any]:
        """The artefact this option runs and the size-based fallbacks."""
        computed: dict[str, Any] = {}
        identity = request.identity
        if identity is None:
            # The legacy path: no engine option serves this model, so the
            # operator's own build is the artefact.
            binary = request.extra.get("legacy_binary_rel")
            if binary:
                computed["binary"] = str(binary)
        elif identity.deployment == Deployment.BINARY:
            # A container option runs an image, not a binary: the binary
            # knob stays unset unless the operator names one.
            computed["binary"] = str(identity.ref)
        files = request.files
        if files is None:
            return computed
        kv_over = int(request.extra.get("kv_quant_over", DEFAULT_KV_QUANT_OVER))
        mmproj_over = int(request.extra.get("mmproj_offload_over", DEFAULT_MMPROJ_OFFLOAD_OVER))
        if files.weight_bytes > kv_over:
            computed["kv_cache"] = "q8_0"
        if files.weight_bytes > mmproj_over:
            computed["mmproj_offload"] = True
        return computed

    def render(self, request: EngineRenderRequest) -> EngineCommand:
        """The llama-swap entry for this model, in the deployment it runs.

        An explicit ``binary`` knob wins: that model runs as a host
        binary, in a config file that may also hold container entries.
        """
        if request.files is None:
            raise ValueError("the llama-server engine needs the model's files")
        files = request.files
        binary = request.knobs.get("binary")
        if binary:
            return self._render_binary(request, files, str(binary))
        identity = request.identity
        if identity is None:
            raise ValueError(
                "no llama-server engine for this model — install one via the Binaries page"
            )
        if identity.deployment == Deployment.CONTAINER:
            return self._render_container(request, files, identity)
        return self._render_binary(request, files, identity.ref)

    def _render_binary(
        self,
        request: EngineRenderRequest,
        files: DetectedFileSet,
        binary: str,
    ) -> EngineCommand:
        """The host-binary deployment: today's command, unchanged."""
        links = model_links(request, files)
        cmd = render_llama_server_cmd(
            binary=binary,
            files=files,
            knobs=request.knobs,
            provenance=request.extra.get("provenance") or {},
            hardcoded_flags=request.extra.get("hardcoded_flags"),
            model_path=str(links[0].link) if links else None,
        )
        return EngineCommand(
            cmd=cmd,
            proxy="http://127.0.0.1:${PORT}",
            env=env_for(request.option.backend, request.device),
            ttl=0,
            links=links,
        )

    def _render_container(
        self,
        request: EngineRenderRequest,
        files: DetectedFileSet,
        identity: EngineIdentity,
    ) -> EngineCommand:
        """The container deployment: a ``docker run`` of the image."""
        cmd = render_llama_server_container_cmd(
            image_ref=identity.ref,
            files=files,
            knobs=request.knobs,
            provenance=request.extra.get("provenance") or {},
            hardcoded_flags=request.extra.get("hardcoded_flags"),
            gpu_args=self._gpu_args(request),
            device_env=env_for(request.option.backend, request.device),
        )
        return EngineCommand(
            cmd=cmd,
            cmd_stop=f"docker stop --time {STOP_GRACE_S} ${{MODEL_ID}}",
            check_endpoint=HEALTH_ENDPOINT,
            proxy="http://127.0.0.1:${PORT}",
            # The device env rides inside the container: llama-swap's
            # ``models.*.env`` would land on the ``docker`` client.
            env=(),
            ttl=0,
            unload_timeout_s=UNLOAD_TIMEOUT_S,
        )

    def _gpu_args(self, request: EngineRenderRequest) -> tuple[str, ...]:
        """The docker arguments that give the container the host's GPU.

        The shape comes from the host snapshot the framework collects:
        the NVIDIA OCI runtime, the NVIDIA CDI specs, or the Vulkan
        render node. A CPU option gets nothing.
        """
        backend = request.option.backend
        if backend == "cuda":
            hardware = request.extra.get("hardware")
            if hardware is None:
                return ()
            return nvidia_gpu_args(hardware).as_args()
        if backend == "vulkan":
            return vulkan_gpu_args()
        return ()

    def agent_export(self, request: EngineRenderRequest) -> AgentModelInfo:
        context_window = _first_int(request.knobs, ("ctx_size", "ctx_min"))
        has_vision = request.files is not None and request.files.mmproj is not None
        vocabulary = request.extra.get("reasoning_effort") or ()
        template_kwargs = request.knobs.get("chat_template_kwargs") or {}
        return AgentModelInfo(
            context_window=context_window,
            has_vision=has_vision,
            reasoning_vocabulary=tuple(str(word) for word in vocabulary),
            thinking_disabled=template_kwargs.get("enable_thinking") is False,
        )


def model_links(request: EngineRenderRequest, files: DetectedFileSet) -> tuple[ModelLink, ...]:
    """The links the generator writes so the engine can load the family.

    A split model is loaded from a directory of links: the shards sit
    side by side under their catalog names, which is how llama.cpp finds
    the siblings of the file it is given. A family of one needs no
    directory.
    """
    if len(files.shards) < 2:
        return ()
    model_dir = request.extra.get("model_dir")
    entry_id = request.extra.get("entry_id")
    if not model_dir or not entry_id:
        return ()
    base = Path(str(model_dir)) / str(entry_id)
    return tuple(ModelLink(source=shard.path, link=base / shard.name) for shard in files.shards)


def render_llama_server_cmd(
    *,
    binary: str,
    files: DetectedFileSet,
    knobs: Mapping[str, Any],
    provenance: Mapping[str, Any],
    hardcoded_flags: tuple[str, ...] | None = None,
    model_path: str | None = None,
) -> str:
    """The llama-server command line for one model, on the host.

    Reads the resolved knob values; the core hands over the values, the
    engine decides what they mean on the command line.

    ``model_path`` overrides the file the server loads: a split family
    is loaded from the link directory, not from the blob.
    """
    sections: list[str] = [f"{binary} \\"]
    sections.extend(
        _llama_server_sections(
            files=files,
            knobs=knobs,
            provenance=provenance,
            model_flag="--model",
            model_path=model_path if model_path is not None else str(files.main),
            mmproj_path=str(files.mmproj) if files.mmproj else None,
            draft_path=str(files.draft) if files.draft else None,
            template_path=_template_path(knobs),
            flags=hardcoded_flags if hardcoded_flags is not None else DEFAULT_HARDCODED_FLAGS,
        )
    )
    if sections and sections[-1].endswith(" \\"):
        sections[-1] = sections[-1][:-2]
    return "\n".join(sections)


def render_llama_server_container_cmd(
    *,
    image_ref: str,
    files: DetectedFileSet,
    knobs: Mapping[str, Any],
    provenance: Mapping[str, Any],
    hardcoded_flags: tuple[str, ...] | None = None,
    gpu_args: tuple[str, ...] = (),
    device_env: tuple[str, ...] = (),
) -> str:
    """The ``docker run`` command that serves one model from the image.

    The container's shape:

    - ``--init`` so the container's PID 1 forwards SIGTERM and reaps the
      child; without it the ``docker stop`` kills the wrapper and the
      server dies uncleanly.
    - ``--rm`` so an unloaded model leaves nothing behind.
    - the published port bound to ``127.0.0.1``: llama-swap's proxy is
      the only client, and ``-p ${PORT}:8080`` would publish every
      model's port on every interface of the node.
    - the model's files mounted read-only, at fixed container paths. The
      mount source is the resolved blob, not the snapshot symlink: the
      symlink points outside the mount and would dangle inside.
    - the device env passed with ``-e``: llama-swap's ``models.*.env``
      would land on the ``docker`` client, not the server.
    - the container's own ``--port`` / ``--host``: the operator's
      ``--port ${PORT}`` / ``--host 127.0.0.1`` are dropped, because the
      host port is published and the server must listen on every
      interface of the container to be reachable through it.
    """
    mounts, paths = _container_mounts(files, knobs)
    flags = _container_flags(
        hardcoded_flags if hardcoded_flags is not None else DEFAULT_HARDCODED_FLAGS
    )
    sections: list[str] = [
        "docker run --init --rm \\",
        "  --name ${MODEL_ID} \\",
        f"  -p 127.0.0.1:${{PORT}}:{CONTAINER_PORT} \\",
    ]
    for mount in mounts:
        sections.append(f"  -v {mount.host_path}:{mount.container_path}:ro \\")
    for arg in gpu_args:
        sections.append(f"  {arg} \\")
    for entry in device_env:
        sections.append(f"  -e {entry} \\")
    sections.append(f"  {image_ref} \\")
    sections.extend(
        _llama_server_sections(
            files=files,
            knobs=knobs,
            provenance=provenance,
            model_flag="-m",
            model_path=paths["model"],
            mmproj_path=paths.get("mmproj"),
            draft_path=paths.get("draft"),
            template_path=paths.get("template"),
            flags=flags,
        )
    )
    if sections and sections[-1].endswith(" \\"):
        sections[-1] = sections[-1][:-2]
    return "\n".join(sections)


def _llama_server_sections(
    *,
    files: DetectedFileSet,
    knobs: Mapping[str, Any],
    provenance: Mapping[str, Any],
    model_flag: str,
    model_path: str,
    mmproj_path: str | None,
    draft_path: str | None,
    template_path: str | None,
    flags: tuple[str, ...],
) -> list[str]:
    """The llama-server arguments, one section per line.

    Shared by the two deployments: the paths differ (host or container),
    the flags do not.
    """
    sections: list[str] = []
    sections.append(f"  {model_flag} {model_path} \\")

    if mmproj_path:
        sections.append(f"  --mmproj {mmproj_path} \\")

    if mmproj_path and knobs.get("mmproj_offload") is True:
        sections.append("  --no-mmproj-offload \\")

    spec = knobs.get("spec")
    if (
        isinstance(spec, dict)
        and spec.get("type") == "draft-mtp"
        and (files.is_mtp or provenance.get("spec") == FieldSource.OVERRIDE)
    ):
        spec_parts = ["--spec-type", "draft-mtp"]
        if "n_max" in spec:
            spec_parts.extend(["--spec-draft-n-max", str(spec["n_max"])])
        if "p_min" in spec:
            spec_parts.extend(["--spec-draft-p-min", str(spec["p_min"])])
        sections.append("  " + " ".join(spec_parts) + " \\")
        if draft_path:
            sections.append(f"  --model-draft {draft_path} \\")

    runtime: list[str] = []
    kv_cache = knobs.get("kv_cache")
    if kv_cache in ("q8_0", "q4_0"):
        runtime.extend(["-ctk", kv_cache, "-ctv", kv_cache])

    ctx_min = knobs.get("ctx_min")
    if isinstance(ctx_min, int):
        runtime.extend(["--fit-ctx", str(ctx_min)])

    ctx_size = knobs.get("ctx_size")
    if isinstance(ctx_size, int):
        runtime.extend(["-c", str(ctx_size)])

    parallel = knobs.get("parallel")
    if isinstance(parallel, int):
        runtime.extend(["--parallel", str(parallel)])

    reasoning_budget = knobs.get("reasoning_budget")
    if isinstance(reasoning_budget, int) and reasoning_budget >= 0:
        runtime.extend(["--reasoning-budget", str(reasoning_budget)])

    reasoning_budget_message = knobs.get("reasoning_budget_message")
    if reasoning_budget_message:
        runtime.extend(["--reasoning-budget-message", shlex.quote(str(reasoning_budget_message))])

    sections.append("  " + " ".join(runtime) + " \\")

    # Always-injected flags (structural + the multi-user memory policy),
    # one per line so the generated cmd reads like the hand-authored
    # configs the generator predates.
    for flag in flags:
        sections.append(f"  {flag} \\")

    if template_path:
        sections.append(f"  --chat-template-file {template_path} \\")

    sampling = knobs.get("sampling")
    if sampling:
        sampling_parts: list[str] = []
        for key, flag in _SAMPLING_FLAGS.items():
            if key in sampling:
                sampling_parts.extend([flag, str(sampling[key])])
        if sampling_parts:
            sections.append("  " + " ".join(sampling_parts) + " \\")

    chat_template_kwargs = knobs.get("chat_template_kwargs")
    if chat_template_kwargs:
        ctk_json = json.dumps(chat_template_kwargs, separators=(",", ":"))
        sections.append(f"  --chat-template-kwargs '{ctk_json}'")

    extra_flags = knobs.get("extra_flags")
    if extra_flags:
        sections.append("  " + " \\\n  ".join(extra_flags) + " \\")

    return sections


def _template_path(knobs: Mapping[str, Any]) -> str | None:
    """The host path of the chat-template file, if the model has one."""
    template = knobs.get("chat_template_file")
    if not template:
        return None
    return resolve_template_file(str(template))


def _container_mounts(
    files: DetectedFileSet,
    knobs: Mapping[str, Any],
) -> tuple[tuple[ContainerFile, ...], Mapping[str, str]]:
    """The files mounted into the container, and their container paths.

    Every shard of the family is mounted read-only under its catalog
    name, so the siblings sit side by side and llama.cpp finds them by
    name. The projector and the draft ride in their own directories,
    under the name the catalog gives them.

    The mount source is the resolved blob, not the snapshot symlink.
    """
    mounts: list[ContainerFile] = []
    paths: dict[str, str] = {}
    if files.shards:
        for shard in files.shards:
            mounts.append(ContainerFile(str(shard.path), f"{CONTAINER_MODEL_DIR}/{shard.name}"))
        paths["model"] = f"{CONTAINER_MODEL_DIR}/{files.shards[0].name}"
    elif files.main is not None:
        name = Path(files.filename).name or Path(files.main).name
        paths["model"] = f"{CONTAINER_MODEL_DIR}/{name}"
        mounts.append(ContainerFile(str(files.main), paths["model"]))
    if files.mmproj is not None:
        mmproj_name = files.mmproj_name or Path(files.mmproj).name
        paths["mmproj"] = f"{CONTAINER_MMPROJ_DIR}/{mmproj_name}"
        mounts.append(ContainerFile(str(files.mmproj), paths["mmproj"]))
    if files.draft is not None:
        draft_name = files.draft_name or Path(files.draft).name
        paths["draft"] = f"{CONTAINER_DRAFT_DIR}/{draft_name}"
        mounts.append(ContainerFile(str(files.draft), paths["draft"]))
    template = _template_path(knobs)
    if template is not None:
        paths["template"] = f"{CONTAINER_TEMPLATE_DIR}/{Path(template).name}"
        mounts.append(ContainerFile(template, paths["template"]))
    return tuple(mounts), paths


def _container_flags(flags: tuple[str, ...]) -> tuple[str, ...]:
    """The injected flags for the container.

    The operator's ``--port`` / ``--host`` are dropped: the container
    listens on its own port and on every interface of the container, and
    the host port is published to it.
    """
    kept = tuple(flag for flag in flags if flag.split(" ", 1)[0] not in ("--port", "--host"))
    return (*kept, f"--port {CONTAINER_PORT} --host {CONTAINER_HOST}")


def _first_int(knobs: Mapping[str, Any], names: tuple[str, ...]) -> int | None:
    for name in names:
        value = knobs.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


ENGINE_MODULE = LlamaServerEngine()


__all__ = [
    "CONTAINER_DRAFT_DIR",
    "CONTAINER_HOST",
    "CONTAINER_MMPROJ_DIR",
    "CONTAINER_MODEL_DIR",
    "CONTAINER_PORT",
    "CONTAINER_TEMPLATE_DIR",
    "DATA_DIR",
    "DEFAULT_HARDCODED_FLAGS",
    "DEFAULT_KV_QUANT_OVER",
    "DEFAULT_MMPROJ_OFFLOAD_OVER",
    "ENGINE_MODULE",
    "HEALTH_ENDPOINT",
    "KV_CACHE_TYPES",
    "STOP_GRACE_S",
    "UNLOAD_TIMEOUT_S",
    "ContainerFile",
    "LlamaServerEngine",
    "env_for",
    "model_links",
    "render_llama_server_cmd",
    "render_llama_server_container_cmd",
    "resolve_template_file",
]
