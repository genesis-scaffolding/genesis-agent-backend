"""The llama-server engine module.

llama-server serves GGUF models. Its knob vocabulary is llama-server's
own: the KV cache is a quant flag (``q8_0`` / ``q4_0``), not a dtype
name, and the binary path is an escape hatch for the forks we track.
The module renders the command line: the core never names a quant flag.
"""

from __future__ import annotations

import json
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ....contracts import ComputeDevice
from .base import (
    AgentModelInfo,
    Deployment,
    DetectedFileSet,
    EngineCommand,
    EngineModule,
    EngineRenderRequest,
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
        binary = request.identity.ref if request.identity is not None else None
        if not binary:
            binary = request.extra.get("legacy_binary_rel")
        if binary:
            computed["binary"] = str(binary)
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
        if request.identity is not None and request.identity.deployment is Deployment.CONTAINER:
            raise NotImplementedError(
                "the llama-server container deployment lands with the image switch"
            )
        files = request.files
        if files is None:
            raise ValueError("the llama-server engine needs the model's files")
        binary = request.knobs.get("binary")
        if not binary and request.identity is not None:
            binary = request.identity.ref
        if not binary:
            raise ValueError(
                "no llama-server binary for this model — install one via the Binaries page"
            )
        cmd = render_llama_server_cmd(
            binary=str(binary),
            files=files,
            knobs=request.knobs,
            provenance=request.extra.get("provenance") or {},
            hardcoded_flags=request.extra.get("hardcoded_flags"),
        )
        return EngineCommand(
            cmd=cmd,
            proxy="http://127.0.0.1:${PORT}",
            env=env_for(request.option.backend, request.device),
            ttl=0,
        )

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


def render_llama_server_cmd(
    *,
    binary: str,
    files: DetectedFileSet,
    knobs: Mapping[str, Any],
    provenance: Mapping[str, Any],
    hardcoded_flags: tuple[str, ...] | None = None,
) -> str:
    """The llama-server command line for one model.

    Reads the resolved knob values; the core hands over the values, the
    engine decides what they mean on the command line.
    """
    sections: list[str] = []
    sections.append(f"{binary} \\")
    sections.append(f"  --model {files.main} \\")

    if files.mmproj:
        sections.append(f"  --mmproj {files.mmproj} \\")

    if files.mmproj and knobs.get("mmproj_offload") is True:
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
        if files.draft:
            sections.append(f"  --model-draft {files.draft} \\")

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
    for flag in hardcoded_flags if hardcoded_flags is not None else DEFAULT_HARDCODED_FLAGS:
        sections.append(f"  {flag} \\")

    chat_template_file = knobs.get("chat_template_file")
    if chat_template_file:
        sections.append(
            f"  --chat-template-file {resolve_template_file(str(chat_template_file))} \\"
        )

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

    if sections and sections[-1].endswith(" \\"):
        sections[-1] = sections[-1][:-2]

    return "\n".join(sections)


def _first_int(knobs: Mapping[str, Any], names: tuple[str, ...]) -> int | None:
    for name in names:
        value = knobs.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


ENGINE_MODULE = LlamaServerEngine()


__all__ = [
    "DATA_DIR",
    "DEFAULT_HARDCODED_FLAGS",
    "DEFAULT_KV_QUANT_OVER",
    "DEFAULT_MMPROJ_OFFLOAD_OVER",
    "ENGINE_MODULE",
    "KV_CACHE_TYPES",
    "LlamaServerEngine",
    "env_for",
    "render_llama_server_cmd",
    "resolve_template_file",
]
