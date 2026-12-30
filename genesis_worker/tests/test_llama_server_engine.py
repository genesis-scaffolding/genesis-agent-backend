"""The llama-server engine module: the rendering it owns."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from genesis_worker.contracts.host import ComputeDevice, GpuDevice, Hardware
from genesis_worker.services.llama_swap.engines.base import (
    Deployment,
    DetectedFileSet,
    EngineIdentity,
    EngineOption,
    EngineRenderRequest,
    ModelKind,
)
from genesis_worker.services.llama_swap.engines.knobs import FieldSource
from genesis_worker.services.llama_swap.engines.llama_server import (
    DEFAULT_HARDCODED_FLAGS,
    LlamaServerEngine,
    env_for,
    render_llama_server_cmd,
)
from genesis_worker.utils.shards import ShardFile


def _files(**overrides: object) -> DetectedFileSet:
    values: dict[str, object] = {
        "main": Path("/models/model.gguf"),
        "filename": "model.gguf",
        "mmproj": None,
        "draft": None,
        "is_mtp": False,
        "weight_bytes": 1_000,
        "model_kind": ModelKind.GGUF,
    }
    values.update(overrides)
    return DetectedFileSet(**values)  # type: ignore[arg-type]


def _option(backend: str = "cuda") -> EngineOption:
    return EngineOption(
        name="llama-server-cuda",
        engine_type="llama-server",
        key="cuda",
        backend=backend,
        model_kinds=("gguf",),
        identity=EngineIdentity(deployment=Deployment.BINARY, ref="/opt/llama-server"),
    )


def _request(**overrides: object) -> EngineRenderRequest:
    values: dict[str, object] = {
        "option": _option(),
        "identity": EngineIdentity(deployment=Deployment.BINARY, ref="/opt/llama-server"),
        "knobs": {"binary": "/opt/llama-server"},
        "files": _files(),
        "device": None,
        "model_kind": ModelKind.GGUF,
        "extra": {},
    }
    values.update(overrides)
    return EngineRenderRequest(**values)  # type: ignore[arg-type]


def test_the_binary_rendering_is_the_command_the_generator_produced() -> None:
    cmd = render_llama_server_cmd(
        binary="/opt/llama-server",
        files=_files(),
        knobs={
            "kv_cache": "q8_0",
            "ctx_min": 131072,
            "parallel": 1,
            "chat_template_file": "/templates/chat.jinja",
            "sampling": {"temp": 1.0, "top_p": 0.95},
        },
        provenance={"spec": FieldSource.RECIPE},
    )
    assert cmd.startswith("/opt/llama-server \\\n  --model /models/model.gguf \\")
    assert "-ctk q8_0 -ctv q8_0" in cmd
    assert "--fit-ctx 131072" in cmd
    assert "--parallel 1" in cmd
    assert "--chat-template-file /templates/chat.jinja" in cmd
    assert "--temp 1.0 --top-p 0.95" in cmd
    for flag in DEFAULT_HARDCODED_FLAGS:
        assert f"  {flag} \\" in cmd


def test_the_spec_flags_need_the_files_or_an_override() -> None:
    """``--spec-type draft-mtp`` only when the files show MTP or the spec is overridden."""
    knobs = {"spec": {"type": "draft-mtp", "n_max": 2}}
    without = render_llama_server_cmd(
        binary="/opt/llama-server",
        files=_files(),
        knobs=knobs,
        provenance={"spec": FieldSource.RECIPE},
    )
    assert "--spec-type" not in without

    with_mtp = render_llama_server_cmd(
        binary="/opt/llama-server",
        files=_files(is_mtp=True, draft=Path("/models/draft.gguf")),
        knobs=knobs,
        provenance={"spec": FieldSource.RECIPE},
    )
    assert "--spec-type draft-mtp --spec-draft-n-max 2" in with_mtp
    assert "--model-draft /models/draft.gguf" in with_mtp

    overridden = render_llama_server_cmd(
        binary="/opt/llama-server",
        files=_files(),
        knobs=knobs,
        provenance={"spec": FieldSource.OVERRIDE},
    )
    assert "--spec-type draft-mtp" in overridden


def test_the_module_renders_the_binary_deployment() -> None:
    command = LlamaServerEngine().render(_request())
    assert command.cmd.startswith("/opt/llama-server \\")
    assert command.proxy == "http://127.0.0.1:${PORT}"
    assert command.ttl == 0
    assert command.env == ()
    assert command.sidecars == ()


def test_the_device_env_comes_from_the_option_backend() -> None:
    device = GpuDevice(vendor="nvidia", index=1, label="RTX 2060")
    command = LlamaServerEngine().render(_request(device=device))
    assert command.env == ("CUDA_VISIBLE_DEVICES=1",)


def test_the_env_helper_is_silent_without_a_device_or_a_backend() -> None:
    device = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    assert env_for("cuda", device) == ("CUDA_VISIBLE_DEVICES=0",)
    assert env_for("cuda", None) == ()
    assert env_for(None, device) == ()
    assert env_for("cpu", device) == ()


# ---------------------------------------------------------------------------
# The container deployment
# ---------------------------------------------------------------------------

IMAGE_REF = "ghcr.io/ggml-org/llama.cpp:server-cuda"


def _container_option(backend: str = "cuda") -> EngineOption:
    return EngineOption(
        name=f"llama-server-{backend}",
        engine_type="llama-server",
        key=backend,
        backend=backend,
        model_kinds=("gguf",),
        identity=EngineIdentity(deployment=Deployment.CONTAINER, ref=IMAGE_REF),
    )


def _container_request(
    *,
    backend: str = "cuda",
    hardware: Hardware | None = None,
    files: DetectedFileSet | None = None,
    knobs: dict | None = None,
    device: ComputeDevice | None = None,
    extra: dict | None = None,
) -> EngineRenderRequest:
    values: dict[str, object] = {
        "option": _container_option(backend),
        "identity": EngineIdentity(deployment=Deployment.CONTAINER, ref=IMAGE_REF),
        "knobs": knobs if knobs is not None else {},
        "files": files if files is not None else _files(),
        "device": device,
        "model_kind": ModelKind.GGUF,
        "extra": {"hardware": hardware} if extra is None else extra,
    }
    return EngineRenderRequest(**values)  # type: ignore[arg-type]


def test_the_binary_rendering_is_byte_identical() -> None:
    """The host-binary deployment did not move: the golden comparison."""
    cmd = render_llama_server_cmd(
        binary="/opt/llama-server",
        files=_files(
            main=Path("/models/model.gguf"),
            mmproj=Path("/models/mmproj.gguf"),
            draft=Path("/models/draft.gguf"),
            is_mtp=True,
        ),
        knobs={
            "kv_cache": "q8_0",
            "ctx_min": 131072,
            "ctx_size": 8192,
            "parallel": 1,
            "mmproj_offload": True,
            "spec": {"type": "draft-mtp", "n_max": 2, "p_min": 0.8},
            "sampling": {"temp": 1.0, "top_p": 0.95},
            "chat_template_file": "/templates/chat.jinja",
            "chat_template_kwargs": {"enable_thinking": False},
            "extra_flags": ["--foo bar"],
        },
        provenance={"spec": FieldSource.RECIPE},
    )
    assert cmd == (
        "/opt/llama-server \\\n"
        "  --model /models/model.gguf \\\n"
        "  --mmproj /models/mmproj.gguf \\\n"
        "  --no-mmproj-offload \\\n"
        "  --spec-type draft-mtp --spec-draft-n-max 2 --spec-draft-p-min 0.8 \\\n"
        "  --model-draft /models/draft.gguf \\\n"
        "  -ctk q8_0 -ctv q8_0 --fit-ctx 131072 -c 8192 --parallel 1 \\\n"
        "  --kv-unified \\\n"
        "  --jinja \\\n"
        "  -fa on \\\n"
        "  --ctx-checkpoints 4 \\\n"
        "  --cache-ram 16384 \\\n"
        "  --port ${PORT} \\\n"
        "  --host 127.0.0.1 \\\n"
        "  --chat-template-file /templates/chat.jinja \\\n"
        "  --temp 1.0 --top-p 0.95 \\\n"
        "  --chat-template-kwargs '{\"enable_thinking\":false}'\n"
        "  --foo bar"
    )


def test_the_container_rendering_carries_the_docker_head_and_the_flags() -> None:
    command = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True))
    )
    cmd = command.cmd
    assert cmd.startswith("docker run --init --rm \\")
    assert "  --name ${MODEL_ID} \\" in cmd
    assert "  -p 127.0.0.1:${PORT}:8080 \\" in cmd
    assert f"  {IMAGE_REF} \\" in cmd
    # The llama-server flags come after the image ref.
    assert cmd.index(IMAGE_REF) < cmd.index("-m /models/model/model.gguf")
    assert "  -m /models/model/model.gguf \\" in cmd


def test_the_container_mounts_the_model_files_read_only() -> None:
    files = _files(
        main=Path("/blobs/main.gguf"),
        filename="main.gguf",
        mmproj=Path("/blobs/mmproj.gguf"),
        draft=Path("/blobs/draft.gguf"),
        is_mtp=True,
    )
    command = LlamaServerEngine().render(
        _container_request(
            hardware=Hardware(nvidia=True, nvidia_cdi=True),
            files=files,
            knobs={
                "chat_template_file": "/templates/chat.jinja",
                "spec": {"type": "draft-mtp", "n_max": 2},
            },
        )
    )
    cmd = command.cmd
    assert "  -v /blobs/main.gguf:/models/model/main.gguf:ro \\" in cmd
    assert "  -v /blobs/mmproj.gguf:/models/mmproj/mmproj.gguf:ro \\" in cmd
    assert "  -v /blobs/draft.gguf:/models/draft/draft.gguf:ro \\" in cmd
    assert "  -v /templates/chat.jinja:/models/template/chat.jinja:ro \\" in cmd
    # The container paths are the ones the server is told to read.
    assert "  --mmproj /models/mmproj/mmproj.gguf \\" in cmd
    assert "  --model-draft /models/draft/draft.gguf \\" in cmd
    assert "  --chat-template-file /models/template/chat.jinja" in cmd
    # The host paths only ride in the mounts, never in the flags.
    flags = cmd.split(IMAGE_REF)[1]
    assert "/blobs/main.gguf" not in flags
    assert "/blobs/mmproj.gguf" not in flags
    assert "/blobs/draft.gguf" not in flags


def test_the_container_drops_the_operator_port_and_host() -> None:
    command = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True))
    )
    cmd = command.cmd
    assert "--port 8080 --host 0.0.0.0" in cmd
    assert "--port ${PORT}" not in cmd
    assert "--host 127.0.0.1" not in cmd


def test_the_device_env_rides_inside_the_container() -> None:
    device = GpuDevice(vendor="nvidia", index=0, label="RTX 2060")
    command = LlamaServerEngine().render(
        _container_request(
            hardware=Hardware(nvidia=True, nvidia_cdi=True),
            device=device,
        )
    )
    assert "  -e CUDA_VISIBLE_DEVICES=0 \\" in command.cmd
    # Not a models.*.env entry: that would land on the docker client.
    assert command.env == ()


def test_the_gpu_arguments_follow_the_host_shape() -> None:
    cdi = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True))
    )
    assert "  --gpus all \\" in cdi.cmd
    assert "--runtime" not in cdi.cmd

    legacy = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_runtime=True))
    )
    assert "  --runtime nvidia \\" in legacy.cmd
    assert "  --gpus driver=nvidia,count=all \\" in legacy.cmd
    assert "--gpus all" not in legacy.cmd


def test_the_vulkan_container_gets_the_render_node(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "genesis_worker.utils.gpu_docker.resolve_group_gids",
        lambda names: (("render", "999"),),
    )
    command = LlamaServerEngine().render(
        _container_request(
            backend="vulkan",
            hardware=Hardware(amd=True),
        )
    )
    assert "  --device /dev/dri \\" in command.cmd
    assert "  --group-add 999 \\" in command.cmd
    assert "--gpus" not in command.cmd


def test_the_cpu_container_has_no_gpu_arguments() -> None:
    command = LlamaServerEngine().render(_container_request(backend="cpu", hardware=Hardware()))
    assert "--gpus" not in command.cmd
    assert "--runtime" not in command.cmd
    assert "--device" not in command.cmd
    assert "--group-add" not in command.cmd


def test_the_container_entry_carries_the_stop_and_the_health_fields() -> None:
    command = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True))
    )
    assert command.cmd_stop == "docker stop --time 30 ${MODEL_ID}"
    assert command.check_endpoint == "/health"
    assert command.proxy == "http://127.0.0.1:${PORT}"
    assert command.unload_timeout_s == 60
    assert command.env == ()
    assert command.sidecars == ()


def test_the_binary_knob_wins_for_its_model() -> None:
    """An explicit binary path renders that model as a host binary."""
    command = LlamaServerEngine().render(
        _container_request(
            hardware=Hardware(nvidia=True, nvidia_cdi=True),
            knobs={"binary": "/opt/llama-server"},
        )
    )
    assert command.cmd.startswith("/opt/llama-server \\")
    assert "docker run" not in command.cmd
    # The host binary still takes the device env.
    assert command.env == ()


def test_the_container_deployment_needs_no_binary() -> None:
    """The computed layer does not turn an image into a binary."""
    request = _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True))
    computed = LlamaServerEngine().computed_knobs(request)
    assert "binary" not in computed
    assert LlamaServerEngine().render(request).cmd.startswith("docker run")


# ---------------------------------------------------------------------------
# A split family: the shards are one model
# ---------------------------------------------------------------------------

SHARD_1 = "Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf"
SHARD_2 = "Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf"
BLOB_1 = "/blobs/e726deb2"
BLOB_2 = "/blobs/419b9385"


def _shard(name: str, path: str, number: int) -> ShardFile:
    return ShardFile(path=Path(path), name=name, number=number, bytes=1_000)


def _sharded_files(**overrides: object) -> DetectedFileSet:
    values: dict[str, object] = {
        "main": Path(BLOB_1),
        "filename": SHARD_1,
        "mmproj": None,
        "draft": None,
        "is_mtp": False,
        "weight_bytes": 2_000,
        "model_kind": ModelKind.GGUF,
        "family": "Qwen4-35B-A3B-UD-Q4_K_M",
        "shards": (
            _shard(SHARD_1, BLOB_1, 1),
            _shard(SHARD_2, BLOB_2, 2),
        ),
    }
    values.update(overrides)
    return DetectedFileSet(**values)  # type: ignore[arg-type]


def test_the_container_mounts_every_shard_of_the_family() -> None:
    """Both shards are mounted, side by side, under their catalog names."""
    command = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True), files=_sharded_files())
    )
    cmd = command.cmd
    assert f"  -v {BLOB_1}:/models/model/{SHARD_1}:ro \\" in cmd
    assert f"  -v {BLOB_2}:/models/model/{SHARD_2}:ro \\" in cmd
    assert cmd.count(" -v ") == 2


def test_the_container_loads_the_first_shard() -> None:
    command = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True), files=_sharded_files())
    )
    cmd = command.cmd
    assert f"  -m /models/model/{SHARD_1} \\" in cmd
    assert f"-m /models/model/{SHARD_2}" not in cmd


def test_the_host_paths_of_the_shards_ride_only_in_the_mounts() -> None:
    command = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True), files=_sharded_files())
    )
    flags = command.cmd.split(IMAGE_REF)[1]
    assert BLOB_1 not in flags
    assert BLOB_2 not in flags


def test_the_projector_is_mounted_under_its_catalog_name() -> None:
    """The mount destination is the readable name, not the blob's hash."""
    files = _sharded_files(mmproj=Path("/blobs/db3ccef7"), mmproj_name="mmproj-BF16.gguf")
    command = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True), files=files)
    )
    cmd = command.cmd
    assert "  -v /blobs/db3ccef7:/models/mmproj/mmproj-BF16.gguf:ro \\" in cmd
    assert "  --mmproj /models/mmproj/mmproj-BF16.gguf \\" in cmd


def test_a_family_of_one_mounts_one_file() -> None:
    files = _sharded_files(shards=(_shard(SHARD_1, BLOB_1, 1),))
    command = LlamaServerEngine().render(
        _container_request(hardware=Hardware(nvidia=True, nvidia_cdi=True), files=files)
    )
    cmd = command.cmd
    assert cmd.count(" -v ") == 1
    assert f"  -v {BLOB_1}:/models/model/{SHARD_1}:ro \\" in cmd
    assert f"  -m /models/model/{SHARD_1} \\" in cmd


def test_the_binary_loads_the_family_from_the_link_directory() -> None:
    """The binary deployment has no mounts, so the shards are linked."""
    command = LlamaServerEngine().render(
        _request(
            files=_sharded_files(),
            extra={"model_dir": "/data/models", "entry_id": "qwen4-35b-a3b-ud-q4-k-m"},
        )
    )
    link_dir = Path("/data/models/qwen4-35b-a3b-ud-q4-k-m")
    assert f"  --model {link_dir / SHARD_1} \\" in command.cmd
    assert len(command.links) == 2
    assert command.links[0].source == Path(BLOB_1)
    assert command.links[0].link == link_dir / SHARD_1
    assert command.links[1].link == link_dir / SHARD_2


def test_the_binary_of_a_family_of_one_keeps_the_blob_path() -> None:
    command = LlamaServerEngine().render(
        _request(extra={"model_dir": "/data/models", "entry_id": "m"})
    )
    assert "  --model /models/model.gguf \\" in command.cmd
    assert command.links == ()


def test_the_link_names_carry_the_shard_suffix() -> None:
    """llama.cpp derives the siblings from the name of the file it loads."""
    command = LlamaServerEngine().render(
        _request(
            files=_sharded_files(),
            extra={"model_dir": "/data/models", "entry_id": "qwen4-35b-a3b-ud-q4-k-m"},
        )
    )
    for link in command.links:
        assert re.search(r"-\d{5}-of-\d{5}\.gguf$", link.link.name)


def test_the_binary_without_a_model_dir_keeps_the_blob_path() -> None:
    """No link directory, no link: the blob is loaded as it was."""
    command = LlamaServerEngine().render(_request(files=_sharded_files()))
    assert "  --model /blobs/e726deb2 \\" in command.cmd
    assert command.links == ()
