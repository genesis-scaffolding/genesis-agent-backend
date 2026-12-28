"""The engine-module interface: what one inference engine type owns.

An engine module knows four things: the artefact its option runs
(identity), the command that starts it (render), the knobs it accepts
and in which vocabulary (knob spec), and what the pi exporter needs to
know about the model (agent export). The core asks; it never names a
dtype or a quant flag itself.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar

from ....contracts import ComputeDevice, ServiceInstall
from ....utils.installables import DockerImageRecord, InstallableRecord
from ....utils.shards import ShardFile
from .knobs import EngineKnobSpec


class ModelKind(StrEnum):
    """The model-file vocabulary — what a weight file is, not who serves it."""

    GGUF = "gguf"
    RAD = "rad"


def model_kind_for_file(path: Path | None) -> ModelKind:
    """A ``.rad`` file is a radiance weight container; anything else is a GGUF."""
    if path is not None and path.suffix.lower() == ".rad":
        return ModelKind.RAD
    return ModelKind.GGUF


class Deployment(StrEnum):
    """How an engine option runs: a host binary or a container."""

    BINARY = "binary"
    CONTAINER = "container"


@dataclass(frozen=True)
class EngineIdentity:
    """The artefact an engine option runs."""

    deployment: Deployment
    ref: str
    version: str | None = None


@dataclass(frozen=True)
class EngineOption:
    """One engine option: a record that carries an engine type, resolved."""

    name: str
    engine_type: str
    key: str | None = None
    backend: str | None = None
    model_kinds: tuple[str, ...] = ()
    identity: EngineIdentity | None = None
    order: int = 0
    # How the option runs: a host binary or a container. Derived from the
    # record's acquisition kind, so it is known even when the artefact is
    # not installed — the UI shows the deployment next to every option.
    deployment: Deployment | None = None


@dataclass(frozen=True)
class SidecarFile:
    """A file an engine wants written next to ``config.yaml``.

    ``hash_key`` is the payload key the file's content hash rides
    under: the knobs live in the file, so without the hash a knob
    change would leave ``config.yaml`` unchanged and llama-swap would
    not reload the model (ADR-044).
    """

    path: Path
    content: str
    hash_key: str = ""


@dataclass(frozen=True)
class ModelLink:
    """A link the generator writes so the engine can load a family of files.

    llama.cpp finds a split model's siblings by name, beside the file it
    is given. The binary deployment has no mounts to lean on, so the
    shards are linked side by side under their catalog names.
    """

    source: Path
    link: Path


@dataclass(frozen=True)
class EngineCommand:
    """The llama-swap entry one engine renders."""

    cmd: str
    cmd_stop: str | None = None
    check_endpoint: str | None = None
    proxy: str | None = None
    env: tuple[str, ...] = ()
    ttl: int = 0
    unload_timeout_s: int | None = None
    sidecars: tuple[SidecarFile, ...] = ()
    links: tuple[ModelLink, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class DetectedFileSet:
    """Auto-detected file paths for one model-weight piece.

    ``main`` and ``piece_bytes`` are per-piece; ``mmproj``, ``draft``,
    and ``is_mtp`` are shared across all pieces in the same entry.

    ``filename`` is the symlink name from the catalog (e.g.
    ``LFM2.5-VL-3B-UD-Q8_K_XL.gguf``), distinct from ``main``
    which is the resolved blob path. Use ``filename`` for entry
    naming and engine detection; use ``main`` for the engine cmd.

    A split GGUF is one model with N files. ``family`` names the
    variant, ``shards`` holds every file of it (the first one is the
    file the engine loads), and ``mmproj_name`` / ``draft_name`` carry
    the catalog names the container mounts them under.
    """

    main: Path | None
    filename: str
    mmproj: Path | None
    draft: Path | None
    is_mtp: bool
    weight_bytes: int
    model_kind: ModelKind = ModelKind.GGUF
    family: str = ""
    shards: tuple[ShardFile, ...] = ()
    mmproj_name: str = ""
    draft_name: str = ""


@dataclass(frozen=True)
class EngineRenderRequest:
    """Everything an engine needs to render one model."""

    option: EngineOption
    identity: EngineIdentity | None = None
    knobs: Mapping[str, Any] = field(default_factory=dict)
    files: DetectedFileSet | None = None
    device: ComputeDevice | None = None
    model_kind: ModelKind = ModelKind.GGUF
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentModelInfo:
    """What the pi exporter needs to know about a model."""

    context_window: int | None = None
    has_vision: bool = False
    reasoning_vocabulary: tuple[str, ...] = ()
    # The model's chat template refuses to think (llama-server's
    # ``enable_thinking: false``). The exporter needs it to decide
    # whether the model gets a thinking ladder at all.
    thinking_disabled: bool = False


class EngineModule(ABC):
    """Everything engine-specific about one inference engine type."""

    engine_type: ClassVar[str]
    model_kinds: ClassVar[tuple[str, ...]] = ()
    # Whether the engine takes the model's device pin. The llama-server
    # pins the device through its env; an engine that picks its own GPU
    # (a container with its own device selection) does not.
    accepts_device_pin: ClassVar[bool] = True
    # The acquisition kinds this engine can run. A module with no
    # host-binary deployment narrows this to the container kinds.
    acquisition_kinds: ClassVar[tuple[str, ...]] = ("github_release", "docker_image")

    def kind_label(self, model_kind: str) -> str:
        """How this engine names the model kind it serves.

        The UI asks the engine that serves a kind how to name it, so
        the core keeps no table of kinds and engine names.
        """
        return model_kind.upper()

    def container_model_path(self, filename: str) -> str | None:
        """The path the model file takes inside the engine's container.

        ``None`` when there is no single container path to show: the
        editor shows the host path alone.
        """
        return None

    def resolve_identity(
        self,
        record: InstallableRecord,
        installable: ServiceInstall | None,
    ) -> EngineIdentity | None:
        """The artefact this option runs, or None when it is not installed.

        The default derives it from the acquisition kind: a docker_image
        record is an image, a github_release record is a binary.
        """
        if installable is None:
            return None
        if isinstance(record, DockerImageRecord):
            # The recorded selection is the tag the worker pulled; without
            # it the image is not installed as far as the engine is concerned.
            tag = installable.installed_version()
            if tag is None:
                return None
            return EngineIdentity(
                deployment=Deployment.CONTAINER,
                ref=f"{record.image}:{tag}",
                version=tag,
            )
        binary = installable.binary_path()
        if binary is None:
            return None
        return EngineIdentity(
            deployment=Deployment.BINARY,
            ref=str(binary),
            version=installable.installed_version(),
        )

    @abstractmethod
    def render(self, request: EngineRenderRequest) -> EngineCommand:
        """The llama-swap entry this option runs as."""

    @abstractmethod
    def knob_spec(self) -> EngineKnobSpec:
        """The knobs this engine accepts, and in which vocabulary."""

    def computed_knobs(self, request: EngineRenderRequest) -> Mapping[str, Any]:
        """The size-based fallback layer (llama-server's kv_cache / mmproj_offload)."""
        return {}

    def agent_export(self, request: EngineRenderRequest) -> AgentModelInfo:
        """What the pi exporter needs to know about the model."""
        return AgentModelInfo()


__all__ = [
    "AgentModelInfo",
    "Deployment",
    "DetectedFileSet",
    "EngineCommand",
    "EngineIdentity",
    "EngineModule",
    "EngineOption",
    "EngineRenderRequest",
    "ModelKind",
    "ModelLink",
    "SidecarFile",
    "model_kind_for_file",
]
