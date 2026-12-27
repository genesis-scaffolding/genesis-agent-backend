"""The radiance engine: its settings, its config file and its command.

Also the engine module: radiance serves ``.rad`` models from a
container, so it has no host-binary deployment.
"""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from ....contracts import ServiceInstall
from ....utils.installables import DockerImageRecord, InstallableRecord
from .base import (
    AgentModelInfo,
    Deployment,
    EngineCommand,
    EngineIdentity,
    EngineModule,
    EngineRenderRequest,
    SidecarFile,
)
from .knobs import EngineKnob, EngineKnobSpec

RADIANCE_INSTALLABLE_NAME = "radiance"

# The payload key the radiance file's content hash rides under.
RADIANCE_CONFIG_HASH_KEY = "radiance_config_hash"

# Where the generated radiance file is mounted inside the container.
CONTAINER_CONFIG_PATH = "/etc/radiance/radiance.yaml"


class KvCacheDtype(StrEnum):
    """The KV cache dtypes radiance serves (its ``kv-cache-dtype`` values)."""

    BF16 = "bf16"
    I8 = "i8"
    I6R = "i6r"
    I4R = "i4r"
    FP8 = "fp8"

    @property
    def hint(self) -> str:
        """One line on what the dtype is and who serves it."""
        return KV_CACHE_DTYPE_HINTS[self]


def _represent_dtype(dumper, data):
    return dumper.represent_str(data.value)


# A recipe body keeps the enum instance, which SafeDumper cannot represent.
yaml.add_representer(KvCacheDtype, _represent_dtype, Dumper=yaml.SafeDumper)


KV_CACHE_DTYPE_HINTS: dict[KvCacheDtype, str] = {
    KvCacheDtype.BF16: "the default cache, 2 bytes an element. Every model serves it.",
    KvCacheDtype.I8: (
        "int8 K and V, one scale per token and head. Half what a token of context "
        "costs. The standard kernel rows serve it."
    ),
    KvCacheDtype.I6R: (
        "the rotated int6 cache, 3/4 of i8's bytes. Needs a plugin that serves it "
        "(the GLM plugin does)."
    ),
    KvCacheDtype.I4R: "the rotated int4 cache, half of i8's bytes. Needs a plugin that serves it.",
    KvCacheDtype.FP8: (
        "E4M3. GLM-5.3's latent cache and DeepSeek-V4.1's compressed latent. Not the "
        "general 8-bit cache: Qwen3.8 does not serve it."
    ),
}

# The knobs that map onto a deployment setting. The rest of the settings
# (the image, the render groups, the config directory) are the host's,
# not the operator's.
_SETTING_KNOBS: tuple[str, ...] = (
    "container_port",
    "gpu_index",
    "group_names",
    "tp",
    "max_model_len",
    "max_num_seqs",
    "kv_cache_dtype",
    "gpu_headroom_mib",
    "ttl_s",
    "unload_timeout_s",
    "stop_grace_s",
    "check_endpoint",
    "extra_docker_args",
    "extra_config",
)


def _coerce_setting(name: str, value: Any) -> Any:
    """The knob value as the setting field wants it."""
    if name == "kv_cache_dtype":
        return KvCacheDtype(str(value))
    if name in ("group_names", "extra_docker_args"):
        return tuple(value)
    if name == "extra_config":
        return dict(value)
    return value


@dataclass(frozen=True)
class RadianceSettings:
    """Resolved radiance deployment settings for one model."""

    image_ref: str
    container_port: int = 8000
    gpu_index: int = 0
    group_names: tuple[str, ...] = ("render", "video")
    group_gids: tuple[tuple[str, str], ...] = ()
    tp: int = 1
    max_model_len: int = 32768
    max_num_seqs: int = 8
    kv_cache_dtype: KvCacheDtype = KvCacheDtype.I8
    gpu_headroom_mib: int = 96
    ttl_s: int = 0
    unload_timeout_s: int = 90
    stop_grace_s: int = 60
    check_endpoint: str = "/v1/models"
    extra_docker_args: tuple[str, ...] = ()
    # Radiance settings this plugin does not model, as the YAML keys of the
    # model's entry (e.g. {"prefix-cache-mib": 1024}).
    extra_config: Mapping[str, Any] = field(default_factory=dict)
    # Where the generated radiance file is written on the host.
    config_dir: Path | None = None
    config_container_path: str = CONTAINER_CONFIG_PATH


def resolve_group_gids(names: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """Resolve host group names to numeric GIDs, omitting groups that do not exist."""
    resolved: list[tuple[str, str]] = []
    for name in names:
        try:
            result = subprocess.run(
                ["getent", "group", name],
                capture_output=True,
                text=True,
                check=False,
            )
        except (FileNotFoundError, OSError):
            return ()
        if result.returncode != 0:
            continue
        fields = result.stdout.strip().split(":")
        if len(fields) < 3 or not fields[2].isdigit():
            continue
        resolved.append((name, fields[2]))
    return tuple(resolved)


def container_model_path(filename: str) -> str:
    """Return the in-container path for a model file."""
    return f"/models/{Path(filename).name}"


def config_path_for(settings: RadianceSettings, entry_id: str) -> Path:
    """The host path of the radiance file that configures one model."""
    if settings.config_dir is None:
        raise ValueError("radiance config_dir is not set")
    return settings.config_dir / f"{entry_id}.yaml"


def render_radiance_config(
    settings: RadianceSettings,
    model_id: str,
    model_container_path: Path | str,
) -> str:
    """Render the radiance YAML file that configures one model.

    Radiance takes its settings from this file and nothing else: the entry
    under ``models`` names the model id requests carry, so it is the id
    llama-swap forwards upstream (the config key).
    """
    model: dict[str, Any] = {
        "model": str(model_container_path),
        "tp": settings.tp,
        "max-num-seqs": settings.max_num_seqs,
        "max-model-len": settings.max_model_len,
        "kv-cache-dtype": str(settings.kv_cache_dtype),
    }
    model.update(settings.extra_config)
    document: dict[str, Any] = {
        "server": {"host": "0.0.0.0", "port": settings.container_port},
        "memory": {"gpu-headroom-mib": settings.gpu_headroom_mib},
        "models": {model_id: model},
    }
    return yaml.safe_dump(document, sort_keys=False, default_flow_style=False)


def render_radiance_cmd(
    settings: RadianceSettings,
    model_host_path: Path | str,
    model_container_path: Path | str,
    config_host_path: Path | str,
) -> str:
    """Render the docker command that starts one radiance model.

    The container's only argument is the config file: radiance refuses every
    other command-line argument, so the settings ride in the mounted file.
    """
    mount = f"{model_host_path}:{model_container_path}:ro"
    config_mount = f"{config_host_path}:{settings.config_container_path}:ro"

    sections = [
        "docker run --init --rm \\",
        "  --name ${MODEL_ID} \\",
        f"  -p ${{PORT}}:{settings.container_port} \\",
        "  --device /dev/kfd \\",
        "  --device /dev/dri \\",
    ]
    for _name, gid in settings.group_gids:
        sections.append(f"  --group-add {gid} \\")
    sections.extend(
        [
            "  --security-opt seccomp=unconfined \\",
            "  --ulimit memlock=-1:-1 \\",
            f"  -e ROCR_VISIBLE_DEVICES={settings.gpu_index} \\",
            f"  -v {shlex.quote(mount)} \\",
            f"  -v {shlex.quote(config_mount)} \\",
        ]
    )
    for arg in settings.extra_docker_args:
        sections.append(f"  {shlex.quote(arg)} \\")
    sections.append(f"  {shlex.quote(settings.image_ref)} \\")
    sections.append(f"  --config {shlex.quote(settings.config_container_path)}")
    return "\n".join(sections)


class RadianceEngine(EngineModule):
    """The radiance engine: ``.rad`` models served from the container."""

    engine_type = "radiance"
    model_kinds = ("rad",)
    # Radiance has no host-binary deployment.
    acquisition_kinds = ("docker_image",)
    # The container picks its own GPU (ROCR_VISIBLE_DEVICES), so the
    # model's device pin does not apply.
    accepts_device_pin = False

    def resolve_identity(
        self,
        record: InstallableRecord,
        installable: ServiceInstall | None,
    ) -> EngineIdentity | None:
        """The image radiance runs, or None: it has no binary form.

        The image ref is the record's, so it is known before the image is
        pulled: the container pulls it on first start. The installed tag
        wins when one is recorded.
        """
        if not isinstance(record, DockerImageRecord):
            return None
        if installable is None:
            return None
        tag = installable.installed_version() or record.default_tag
        return EngineIdentity(
            deployment=Deployment.CONTAINER,
            ref=f"{record.image}:{tag}",
            version=tag,
        )

    def knob_spec(self) -> EngineKnobSpec:
        return EngineKnobSpec(
            knobs=(
                EngineKnob(
                    name="tp",
                    label="Tensor parallel",
                    kind="int",
                    minimum=1,
                    help="How many GPUs the model is split across.",
                ),
                EngineKnob(
                    name="max_model_len",
                    label="Max model length",
                    kind="int",
                    minimum=0,
                    help="The context window radiance serves the model with.",
                ),
                EngineKnob(
                    name="max_num_seqs",
                    label="Max sequences",
                    kind="int",
                    minimum=1,
                    help="How many sequences radiance serves at once.",
                ),
                EngineKnob(
                    name="kv_cache_dtype",
                    label="KV cache dtype",
                    kind="select",
                    vocabulary=tuple(member.value for member in KvCacheDtype),
                    hints={member.value: member.hint for member in KvCacheDtype},
                    help="The KV cache dtype radiance serves.",
                ),
                EngineKnob(
                    name="gpu_headroom_mib",
                    label="GPU headroom (MiB)",
                    kind="int",
                    minimum=0,
                    help="The VRAM radiance keeps free for other work.",
                ),
                EngineKnob(
                    name="ttl_s",
                    label="Idle TTL (s)",
                    kind="int",
                    minimum=0,
                    help="How long an idle model is kept before it is unloaded.",
                ),
                EngineKnob(
                    name="unload_timeout_s",
                    label="Unload timeout (s)",
                    kind="int",
                    minimum=0,
                    help="How long an unload may take before it is forced.",
                ),
                EngineKnob(
                    name="stop_grace_s",
                    label="Stop grace (s)",
                    kind="int",
                    minimum=0,
                    help="How long the container gets to shut down cleanly.",
                ),
                EngineKnob(
                    name="check_endpoint",
                    label="Health endpoint",
                    kind="str",
                    help="The endpoint llama-swap probes to call the model ready.",
                ),
                EngineKnob(
                    name="extra_docker_args",
                    label="Extra docker args",
                    kind="list",
                    help="Docker arguments added to the container run.",
                ),
                EngineKnob(
                    name="extra_config",
                    label="Extra config",
                    kind="mapping",
                    help="Radiance settings this plugin does not model, as YAML keys.",
                ),
                EngineKnob(
                    name="container_port",
                    label="Container port",
                    kind="int",
                    minimum=1,
                    help="The port radiance listens on inside the container.",
                ),
                EngineKnob(
                    name="gpu_index",
                    label="GPU index",
                    kind="int",
                    minimum=0,
                    help="Which GPU the container serves on (ROCR_VISIBLE_DEVICES).",
                ),
                EngineKnob(
                    name="group_names",
                    label="Render groups",
                    kind="list",
                    help="The host groups the container joins (render, video).",
                ),
            )
        )

    def render(self, request: EngineRenderRequest) -> EngineCommand:
        """The radiance container command, plus the config file it mounts."""
        files = request.files
        if files is None or files.main is None:
            raise ValueError("the radiance engine needs the model's main file")
        settings = self._settings(request)
        entry_id = str(request.extra.get("entry_id") or files.filename)
        model_path = container_model_path(files.filename)
        config_path = config_path_for(settings, entry_id)
        config_text = render_radiance_config(settings, entry_id, model_path)
        cmd = render_radiance_cmd(settings, files.main, model_path, config_path)
        return EngineCommand(
            cmd=cmd,
            cmd_stop=f"docker stop --time {settings.stop_grace_s} ${{MODEL_ID}}",
            check_endpoint=settings.check_endpoint,
            proxy="http://127.0.0.1:${PORT}",
            ttl=settings.ttl_s,
            unload_timeout_s=settings.unload_timeout_s,
            sidecars=(
                SidecarFile(
                    path=config_path,
                    content=config_text,
                    hash_key=RADIANCE_CONFIG_HASH_KEY,
                ),
            ),
        )

    def agent_export(self, request: EngineRenderRequest) -> AgentModelInfo:
        max_model_len = request.knobs.get("max_model_len")
        return AgentModelInfo(
            context_window=int(max_model_len) if isinstance(max_model_len, int) else None,
            has_vision=False,
        )

    def _settings(self, request: EngineRenderRequest) -> RadianceSettings:
        """The deployment settings: the resolved knobs over the defaults."""
        context = request.extra.get("deployment") or {}
        image_ref = ""
        if request.identity is not None:
            image_ref = request.identity.ref
        elif context.get("image_ref"):
            image_ref = str(context["image_ref"])
        if not image_ref:
            raise ValueError(
                "no radiance image for this model — enable the radiance installable "
                "on the Binaries page"
            )
        overrides: dict[str, Any] = {}
        for name in _SETTING_KNOBS:
            value = request.knobs.get(name)
            if value is None:
                continue
            overrides[name] = _coerce_setting(name, value)
        group_names = tuple(overrides.pop("group_names", ("render", "video")))
        return replace(
            RadianceSettings(image_ref=image_ref),
            group_names=group_names,
            group_gids=resolve_group_gids(group_names),
            config_dir=context.get("config_dir"),
            **overrides,
        )


ENGINE_MODULE = RadianceEngine()


__all__ = [
    "CONTAINER_CONFIG_PATH",
    "ENGINE_MODULE",
    "KV_CACHE_DTYPE_HINTS",
    "RADIANCE_CONFIG_HASH_KEY",
    "RADIANCE_INSTALLABLE_NAME",
    "KvCacheDtype",
    "RadianceEngine",
    "RadianceSettings",
    "config_path_for",
    "container_model_path",
    "render_radiance_cmd",
    "render_radiance_config",
    "resolve_group_gids",
]
