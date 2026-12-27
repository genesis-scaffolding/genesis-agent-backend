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
                    kind="str",
                    per_model=True,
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
                    kind="mapping",
                    help="The speculative decoding spec (--spec-type draft-mtp).",
                ),
                EngineKnob(
                    name="sampling",
                    label="Sampling",
                    kind="mapping",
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

    def render(self, request: EngineRenderRequest) -> EngineCommand:
        if request.identity.deployment is Deployment.CONTAINER:
            raise NotImplementedError(
                "the llama-server container deployment lands with the image switch"
            )
        files = request.files
        if files is None:
            raise ValueError("the llama-server engine needs the model's files")
        binary = request.knobs.get("binary") or request.identity.ref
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
        vocabulary = request.knobs.get("reasoning_effort") or ()
        return AgentModelInfo(
            context_window=context_window,
            has_vision=has_vision,
            reasoning_vocabulary=tuple(str(word) for word in vocabulary),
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
        sections.append(f"  --chat-template-file {chat_template_file} \\")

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
    "DEFAULT_HARDCODED_FLAGS",
    "ENGINE_MODULE",
    "KV_CACHE_TYPES",
    "LlamaServerEngine",
    "env_for",
    "render_llama_server_cmd",
]
