"""The llama-server engine module: the rendering it owns."""

from __future__ import annotations

from pathlib import Path

import pytest

from genesis_worker.contracts.host import GpuDevice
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


def test_the_container_deployment_is_not_implemented_yet() -> None:
    """The image switch lands with the container records (phase 5)."""
    request = _request(
        identity=EngineIdentity(deployment=Deployment.CONTAINER, ref="ghcr.io/llama.cpp:server")
    )
    with pytest.raises(NotImplementedError):
        LlamaServerEngine().render(request)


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
