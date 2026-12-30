"""Tests for radiance engine detection, config rendering and command rendering."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from genesis_worker.services.llama_swap.engines import radiance as radiance_module
from genesis_worker.services.llama_swap.engines.base import (
    Deployment,
    DetectedFileSet,
    EngineIdentity,
    EngineOption,
    EngineRenderRequest,
    ModelKind,
    model_kind_for_file,
)
from genesis_worker.services.llama_swap.engines.knobs import validate_knobs
from genesis_worker.services.llama_swap.engines.radiance import (
    CONTAINER_CONFIG_PATH,
    RADIANCE_CONFIG_HASH_KEY,
    KvCacheDtype,
    RadianceEngine,
    RadianceSettings,
    config_path_for,
    render_radiance_cmd,
    render_radiance_config,
    resolve_group_gids,
)

CONFIG_DIR = Path("/var/lib/genesis/llama-swap/radiance")


@pytest.fixture(autouse=True)
def _stub_group_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host's render groups: fixed, so the command is deterministic."""
    monkeypatch.setattr(
        radiance_module,
        "resolve_group_gids",
        lambda names: (("render", "992"), ("video", "44")),
    )


def _settings(**overrides: object) -> RadianceSettings:
    values: dict[str, object] = {
        "image_ref": "stilldeadcode/radiance:latest",
        "group_gids": (("render", "992"), ("video", "44")),
        "config_dir": CONFIG_DIR,
    }
    values.update(overrides)
    return RadianceSettings(**values)  # type: ignore[arg-type]


def _config(**overrides: object) -> dict:
    text = render_radiance_config(
        _settings(**overrides),
        "qwen3-8-27b-mxfp4",
        "/models/qwen3.8-27b-mxfp4.rad",
    )
    document = yaml.safe_load(text)
    assert isinstance(document, dict)
    return document


def _cmd(**overrides: object) -> str:
    return render_radiance_cmd(
        _settings(**overrides),
        "/host/model.rad",
        "/models/model.rad",
        CONFIG_DIR / "qwen3-8-27b-mxfp4.yaml",
    )


def _spec():
    return RadianceEngine().knob_spec()


def test_max_model_len_zero_is_valid() -> None:
    """A context of zero is the model's own training context."""
    validate_knobs(_spec(), {"max_model_len": 0}, source="test")


def test_tp_and_max_num_seqs_reject_zero() -> None:
    with pytest.raises(Exception):
        validate_knobs(_spec(), {"tp": 0}, source="test")
    with pytest.raises(Exception):
        validate_knobs(_spec(), {"max_num_seqs": 0}, source="test")


def test_model_kind_for_file_detects_rad() -> None:
    assert model_kind_for_file(Path("model.rad")) == ModelKind.RAD
    assert model_kind_for_file(Path("MODEL.RAD")) == ModelKind.RAD


def test_model_kind_for_file_defaults_to_gguf() -> None:
    assert model_kind_for_file(Path("model.gguf")) == ModelKind.GGUF


def test_model_kind_for_file_handles_none() -> None:
    assert model_kind_for_file(None) == ModelKind.GGUF


def test_resolve_group_gids_returns_numbers_for_known_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        name = args[-1]
        gid = {"render": "992", "video": "44"}[name]
        return subprocess.CompletedProcess(args, 0, f"{name}:x:{gid}:", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert resolve_group_gids(("render", "video")) == (("render", "992"), ("video", "44"))


def test_resolve_group_gids_omits_unknown_group(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        name = args[-1]
        if name == "render":
            return subprocess.CompletedProcess(args, 0, "render:x:992:", "")
        return subprocess.CompletedProcess(args, 2, "", "not found")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert resolve_group_gids(("render", "missing")) == (("render", "992"),)


def test_resolve_group_gids_returns_empty_when_getent_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert resolve_group_gids(("render", "video")) == ()


# ---------------------------------------------------------------------------
# The kv-cache dtype vocabulary
# ---------------------------------------------------------------------------


def test_kv_cache_dtype_vocabulary_is_the_one_radiance_serves() -> None:
    assert [member.value for member in KvCacheDtype] == ["bf16", "i8", "i6r", "i4r", "fp8"]


def test_kv_cache_dtype_defaults_to_i8() -> None:
    assert _settings().kv_cache_dtype == KvCacheDtype.I8


def test_kv_cache_dtype_rejects_the_packed_caches() -> None:
    with pytest.raises(Exception):
        validate_knobs(_spec(), {"kv_cache_dtype": "fp8_v4"}, source="test")
    with pytest.raises(Exception):
        validate_knobs(_spec(), {"kv_cache_dtype": "k6_v4"}, source="test")


def test_every_kv_cache_dtype_has_a_hint() -> None:
    for member in KvCacheDtype:
        assert member.hint


# ---------------------------------------------------------------------------
# The config file
# ---------------------------------------------------------------------------


def test_config_names_the_model_under_models() -> None:
    document = _config()
    assert list(document["models"]) == ["qwen3-8-27b-mxfp4"]
    assert document["models"]["qwen3-8-27b-mxfp4"]["model"] == "/models/qwen3.8-27b-mxfp4.rad"


def test_config_carries_the_server_and_memory_levels() -> None:
    document = _config(container_port=8000, gpu_headroom_mib=96)
    assert document["server"] == {"host": "0.0.0.0", "port": 8000}
    assert document["memory"] == {"gpu-headroom-mib": 96}


def test_config_carries_the_knobs() -> None:
    model = _config(tp=2, max_num_seqs=16, max_model_len=131072)["models"]["qwen3-8-27b-mxfp4"]
    assert model["tp"] == 2
    assert model["max-num-seqs"] == 16
    assert model["max-model-len"] == 131072


def test_config_carries_the_kv_cache_dtype_as_a_plain_string() -> None:
    model = _config(kv_cache_dtype=KvCacheDtype.I8)["models"]["qwen3-8-27b-mxfp4"]
    assert model["kv-cache-dtype"] == "i8"


def test_config_merges_the_extra_config_into_the_model() -> None:
    model = _config(extra_config={"prefix-cache-mib": 1024})["models"]["qwen3-8-27b-mxfp4"]
    assert model["prefix-cache-mib"] == 1024


def test_config_extra_config_wins_over_a_managed_key() -> None:
    model = _config(extra_config={"tp": 8})["models"]["qwen3-8-27b-mxfp4"]
    assert model["tp"] == 8


def test_config_carries_no_level_radiance_does_not_know() -> None:
    document = _config()
    assert set(document) == {"server", "memory", "models"}


def test_config_path_is_the_entry_id_under_the_config_dir() -> None:
    assert config_path_for(_settings(), "qwen3-8-27b-mxfp4") == (
        CONFIG_DIR / "qwen3-8-27b-mxfp4.yaml"
    )


def test_config_path_needs_a_config_dir() -> None:
    with pytest.raises(ValueError):
        config_path_for(_settings(config_dir=None), "qwen3-8-27b-mxfp4")


# ---------------------------------------------------------------------------
# The command
# ---------------------------------------------------------------------------


def test_cmd_contains_docker_run_and_model_mount() -> None:
    cmd = render_radiance_cmd(
        _settings(),
        Path("/models/qwen3.8-27b-mxfp4.rad"),
        "/models/qwen3.8-27b-mxfp4.rad",
        CONFIG_DIR / "qwen3-8-27b-mxfp4.yaml",
    )
    assert cmd.startswith("docker run --init --rm")
    assert "-v /models/qwen3.8-27b-mxfp4.rad:/models/qwen3.8-27b-mxfp4.rad:ro" in cmd


def test_cmd_mounts_the_config_file() -> None:
    cmd = _cmd()
    assert f"-v {CONFIG_DIR / 'qwen3-8-27b-mxfp4.yaml'}:{CONTAINER_CONFIG_PATH}:ro" in cmd


def test_cmd_passes_only_the_config_to_radiance() -> None:
    cmd = _cmd()
    assert cmd.endswith(f"--config {CONTAINER_CONFIG_PATH}")
    assert "--model" not in cmd
    assert "--tp" not in cmd
    assert "--max-num-seqs" not in cmd
    assert "--max-model-len" not in cmd
    assert "--kv-cache-dtype" not in cmd
    assert "--gpu-headroom-mib" not in cmd


def test_cmd_uses_numeric_group_ids() -> None:
    cmd = _cmd()
    assert "--group-add 992" in cmd
    assert "--group-add 44" in cmd
    assert "--group-add render" not in cmd


def test_cmd_has_no_shell_metacharacters() -> None:
    cmd = _cmd()
    for metacharacter in ("$(", ")", "|", ";", "&&", "`"):
        assert metacharacter not in cmd


def test_cmd_uses_rocr_visible_devices_only() -> None:
    cmd = _cmd()
    assert "-e ROCR_VISIBLE_DEVICES=0" in cmd
    assert "HIP_VISIBLE_DEVICES" not in cmd


def test_cmd_publishes_port_and_binds_container_port() -> None:
    cmd = _cmd()
    assert "-p ${PORT}:8000" in cmd


def test_cmd_keeps_the_extra_docker_args() -> None:
    cmd = _cmd(extra_docker_args=("--shm-size", "16g"))
    assert "--shm-size" in cmd
    assert "16g" in cmd


# ---------------------------------------------------------------------------
# The module interface
# ---------------------------------------------------------------------------


def _render_request(settings: RadianceSettings, entry_id: str = "qwen3-8-27b-mxfp4"):
    """A render request for one radiance model."""
    option = EngineOption(
        name="radiance",
        engine_type="radiance",
        key="radiance",
        backend="rocm",
        model_kinds=("rad",),
        identity=EngineIdentity(deployment=Deployment.CONTAINER, ref=settings.image_ref),
    )
    return EngineRenderRequest(
        option=option,
        identity=option.identity,  # type: ignore[arg-type]
        knobs={
            "tp": settings.tp,
            "max_model_len": settings.max_model_len,
            "max_num_seqs": settings.max_num_seqs,
            "kv_cache_dtype": settings.kv_cache_dtype,
            "gpu_headroom_mib": settings.gpu_headroom_mib,
            "extra_config": dict(settings.extra_config),
            "container_port": settings.container_port,
            "gpu_index": settings.gpu_index,
            "group_names": list(settings.group_names),
            "ttl_s": settings.ttl_s,
            "unload_timeout_s": settings.unload_timeout_s,
            "stop_grace_s": settings.stop_grace_s,
            "check_endpoint": settings.check_endpoint,
            "extra_docker_args": list(settings.extra_docker_args),
        },
        files=DetectedFileSet(
            main=Path("/models/qwen3.8-27b-mxfp4.rad"),
            filename="qwen3.8-27b-mxfp4.rad",
            mmproj=None,
            draft=None,
            is_mtp=False,
            weight_bytes=19_000_000_000,
            model_kind=ModelKind.RAD,
        ),
        device=None,
        model_kind=ModelKind.RAD,
        extra={
            "entry_id": entry_id,
            "deployment": {
                "image_ref": settings.image_ref,
                "config_dir": settings.config_dir,
            },
        },
    )


def test_the_module_renders_the_container_command() -> None:
    settings = _settings()
    command = RadianceEngine().render(_render_request(settings))
    assert command.cmd.startswith("docker run --init --rm")
    assert command.cmd_stop == "docker stop --time 60 ${MODEL_ID}"
    assert command.check_endpoint == "/v1/models"
    assert command.proxy == "http://127.0.0.1:${PORT}"
    assert command.ttl == settings.ttl_s
    assert command.unload_timeout_s == settings.unload_timeout_s
    assert command.env == ()


def test_the_module_returns_its_config_file_as_a_sidecar() -> None:
    settings = _settings()
    command = RadianceEngine().render(_render_request(settings))
    assert len(command.sidecars) == 1
    sidecar = command.sidecars[0]
    assert sidecar.path == CONFIG_DIR / "qwen3-8-27b-mxfp4.yaml"
    assert sidecar.hash_key == RADIANCE_CONFIG_HASH_KEY
    document = yaml.safe_load(sidecar.content)
    assert list(document["models"]) == ["qwen3-8-27b-mxfp4"]


def test_the_rendered_command_matches_the_standalone_renderer() -> None:
    """The module's command is the command the renderer produces."""
    settings = _settings()
    command = RadianceEngine().render(_render_request(settings))
    expected = render_radiance_cmd(
        settings,
        Path("/models/qwen3.8-27b-mxfp4.rad"),
        "/models/qwen3.8-27b-mxfp4.rad",
        CONFIG_DIR / "qwen3-8-27b-mxfp4.yaml",
    )
    assert command.cmd == expected
