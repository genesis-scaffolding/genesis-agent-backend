"""The llama-server engine module.

llama-server serves GGUF models. Its knob vocabulary is llama-server's
own: the KV cache is a quant flag (``q8_0`` / ``q4_0``), not a dtype
name, and the binary path is an escape hatch for the forks we track.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .base import (
    AgentModelInfo,
    EngineCommand,
    EngineModule,
    EngineRenderRequest,
)
from .knobs import EngineKnob, EngineKnobSpec

# The KV cache types llama-server's ``-ctk`` / ``-ctv`` flags accept.
KV_CACHE_TYPES = ("q8_0", "q4_0")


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
        raise NotImplementedError("llama-server rendering lands with the generator delegation")

    def agent_export(self, request: EngineRenderRequest) -> AgentModelInfo:
        context_window = _first_int(request.knobs, ("ctx_size", "ctx_min"))
        has_vision = request.files is not None and request.files.mmproj is not None
        vocabulary = request.knobs.get("reasoning_effort") or ()
        return AgentModelInfo(
            context_window=context_window,
            has_vision=has_vision,
            reasoning_vocabulary=tuple(str(word) for word in vocabulary),
        )


def _first_int(knobs: Mapping[str, Any], names: tuple[str, ...]) -> int | None:
    for name in names:
        value = knobs.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


ENGINE_MODULE = LlamaServerEngine()


__all__ = ["ENGINE_MODULE", "KV_CACHE_TYPES", "LlamaServerEngine"]
