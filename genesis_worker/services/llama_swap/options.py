"""Options this service accepts under ``settings.services.llama_swap``."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, model_validator

from ...contracts.host import ComputeDevice
from ...utils.installables import InstallableRecord


class LlamaSwapOptions(BaseModel):
    # Bind address for the main llama-swap process. ``0.0.0.0`` makes the
    # service reachable from other machines on the LAN/VPN, not just
    # localhost. Override via ``GENESIS_SERVICES__LLAMA_SWAP__LISTEN_ADDR``.
    listen_addr: str = "0.0.0.0:8080"
    # Hostname that *clients* (the dashboard, pi-agent) should use in URLs
    # they generate. Distinct from ``listen_addr`` because the bind address
    # is what the process listens on (``0.0.0.0``); clients can't connect to
    # ``0.0.0.0`` — they need the machine's resolvable hostname. Defaults
    # to ``socket.gethostname()``; override via the env var when the
    # machine has multiple hostnames or a private DNS one.
    public_host: str | None = None
    session_name: str = "swap"
    health_timeout_s: float = 60.0
    kv_quant_over_bytes: int = 25_000_000_000
    mmproj_offload_over_bytes: int = 25_000_000_000
    default_binary_rel: str = "vendor/llama.cpp/build/bin/llama-server"
    # Which framework-managed llama-server binary the config generator
    # should use as the default. ``"auto"`` picks via hardware detection:
    # NVIDIA GPU + cuda installed → cuda; else vulkan; else cpu. The
    # explicit variant key overrides auto when the matching installable is
    # on disk. ``None`` falls back to the legacy ``default_binary_rel`` path.
    # Default is ``"auto"`` so the framework-managed binary wins without a
    # one-time setup step. Override via
    # ``GENESIS_SERVICES__LLAMA_SWAP__LLAMA_SERVER_VARIANT``.
    llama_server_variant: str | None = "auto"
    # Pin a specific compute device. ``None`` falls back to the smart
    # auto-pick (NVIDIA 0 → AMD 0 → Intel 0 → CPU). When set, the
    # matching variant binary is required — the service fails loud at
    # config-regen time if the binary is missing or the vendor has no
    # framework-managed variant. Persistence follows the standard
    # flat-key path under ``Settings.services.llama_swap``; pydantic
    # serializes ``ComputeDevice`` polymorphically by type (GpuDevice
    # → ``{vendor, index, label}``, CpuDevice → ``{}``). Override via
    # ``GENESIS_SERVICES__LLAMA_SWAP__DEFAULT_DEVICE``.
    default_device: ComputeDevice | None = None
    # Always-injected llama-server cmd flags (see the llama-server module's
    # DEFAULT_HARDCODED_FLAGS). ``None`` = use the framework defaults;
    # a non-empty list replaces them wholesale. Persisted through the
    # per-service JSON sidecar (list-typed, like comfyui's extra_args);
    # edited on the status page's "Server flags" section.
    hardcoded_flags: list[str] | None = None
    # The service-level knob slices, per engine type: the knobs the
    # operator sets for every model that engine serves. The engine's own
    # spec validates them, so a value the engine would reject is refused
    # rather than silently ignored.
    engines: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # The service-level engine choice, per model kind: the selection key
    # the operator wants for that kind ("for GGUF models I want the CUDA
    # build"). A kind that is absent leaves the choice to the cascade.
    service_engine_keys: dict[str, str] = Field(default_factory=dict)
    # Global llama-swap health-check budget in seconds. Radiance loads large
    # models before opening its HTTP server, so this covers a multi-minute load.
    health_check_timeout_s: int = Field(default=600, ge=0)
    # User-defined installable records. Seed records are merged underneath
    # these by the service; a user record replaces the seed with the same name.
    installables: list[InstallableRecord] = Field(default_factory=list)

    config_path: Path | None = None
    recipes_path: Path | None = None
    log_file: Path | None = None

    @model_validator(mode="before")
    @classmethod
    def _fold_legacy_options(cls, data: Any) -> Any:
        """The pre-registry option slices are read once and folded in.

        The ``radiance`` slice becomes ``engines.radiance``; the explicit
        slice wins on a key collision.
        """
        if not isinstance(data, dict):
            return data
        legacy = data.get("radiance")
        if legacy is None:
            return data
        folded = dict(data)
        engines = dict(folded.get("engines") or {})
        radiance = dict(engines.get("radiance") or {})
        for key, value in dict(legacy).items():
            radiance.setdefault(key, value)
        engines["radiance"] = radiance
        folded["engines"] = engines
        folded.pop("radiance", None)
        warnings.warn(
            "the llama_swap 'radiance' option slice is deprecated; use 'engines.radiance' instead",
            FutureWarning,
            stacklevel=2,
        )
        return folded


__all__ = ["LlamaSwapOptions"]
