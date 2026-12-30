"""GPU access for a container, from the host's hardware snapshot.

One place that knows how a host's GPU snapshot turns into docker
arguments, so the plugins cannot drift. ComfyUI and llama-server both
need the NVIDIA shapes; the Vulkan shape needs the host's render group.

The shapes:

- **NVIDIA, legacy path** (Docker ≤ 28 with the ``nvidia`` OCI runtime
  registered with the daemon): ``--runtime nvidia --gpus
  driver=nvidia,count=all``. The toolkit injects ``/dev/nvidia*`` via
  the OCI hook chain.
- **NVIDIA, CDI path** (Docker 29+, where the legacy runtime is no
  longer registered but the toolkit's CDI specs are): ``--gpus all``.
  The daemon injects the devices itself.
- **Neither**: no GPU arguments at all. The container starts without a
  GPU — it does not fail, it runs on the CPU.

``count=all`` rather than ``count=1``: the device pin is a
``CUDA_VISIBLE_DEVICES`` index *inside* the container, so the container
must see every GPU for the pinned index to exist.
"""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from dataclasses import dataclass

from ..contracts.host import Hardware

# The render node a Vulkan container opens.
VULKAN_DEVICE = "/dev/dri"

# The host groups that own the render node. The name differs between
# distributions ("render" on Arch, "video" on Debian), so both are
# resolved and the ones that exist are joined.
DEFAULT_RENDER_GROUPS = ("render", "video")


@dataclass(frozen=True)
class GpuDockerArgs:
    """The docker arguments that expose the host's accelerators to a container."""

    runtime: str | None = None
    gpu_flags: tuple[str, ...] = ()

    def as_args(self) -> tuple[str, ...]:
        """The complete docker arguments, one string each.

        A command line reads better whole (``--gpus all``) than split
        into a flag and its value.
        """
        args: list[str] = []
        if self.runtime:
            args.append(f"--runtime {self.runtime}")
        if self.gpu_flags:
            args.append(f"--gpus {','.join(self.gpu_flags)}")
        return tuple(args)


def nvidia_gpu_args(
    hardware: Hardware,
    *,
    runtime: str = "nvidia",
    driver: str = "nvidia",
    count: str = "all",
) -> GpuDockerArgs:
    """The docker arguments that give a container access to the NVIDIA GPUs.

    The host snapshot says which shape the daemon understands: the
    legacy OCI runtime, the CDI specs, or neither.
    """
    if hardware.nvidia_runtime:
        return GpuDockerArgs(runtime=runtime, gpu_flags=(f"driver={driver}", f"count={count}"))
    if hardware.nvidia_cdi:
        return GpuDockerArgs(gpu_flags=("all",))
    return GpuDockerArgs()


def vulkan_gpu_args(group_names: Iterable[str] = DEFAULT_RENDER_GROUPS) -> tuple[str, ...]:
    """The docker arguments that give a container access to the render nodes.

    Vulkan has no Docker runtime integration: the container gets the
    render node device directly and joins the host group that owns it.
    """
    args = [f"--device {VULKAN_DEVICE}"]
    for _name, gid in resolve_group_gids(group_names):
        args.append(f"--group-add {gid}")
    return tuple(args)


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


__all__ = [
    "DEFAULT_RENDER_GROUPS",
    "VULKAN_DEVICE",
    "GpuDockerArgs",
    "nvidia_gpu_args",
    "resolve_group_gids",
    "vulkan_gpu_args",
]
