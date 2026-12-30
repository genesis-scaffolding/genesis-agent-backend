"""The engine-module registry: discovery, lookup, and the module interface."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from genesis_worker.contracts import (
    AcquireSession,
    InstallState,
    InstallVersion,
    ServiceInstall,
)
from genesis_worker.contracts.catalog import Catalog, ModelEntry, ModelPiece
from genesis_worker.services.llama_swap import engines
from genesis_worker.services.llama_swap.engines import (
    EngineRegistry,
    UnknownEngineType,
    engine_acquisition_kinds,
    engine_module,
    known_engine_types,
    register,
)
from genesis_worker.services.llama_swap.engines import base as engine_base
from genesis_worker.services.llama_swap.engines.base import (
    Deployment,
    EngineIdentity,
    EngineModule,
    EngineOption,
    ModelKind,
)
from genesis_worker.services.llama_swap.engines.llama_server import LlamaServerEngine
from genesis_worker.services.llama_swap.engines.radiance import RadianceEngine
from genesis_worker.services.llama_swap.generate_config import BuildOptions, build_config
from genesis_worker.services.llama_swap.recipes import BUNDLED_RECIPES_PATH, Recipes
from genesis_worker.services.llama_swap.service import LlamaSwapService
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.installables import DockerImageRecord, GithubReleaseRecord

DROP_IN_MODULE = '''
"""A drop-in engine module: the acceptance test for the registry."""

from genesis_worker.services.llama_swap.engines.base import (
    AgentModelInfo,
    EngineCommand,
    EngineModule,
    EngineRenderRequest,
)
from genesis_worker.services.llama_swap.engines.knobs import EngineKnobSpec


class DropInEngine(EngineModule):
    engine_type = "drop-in"
    model_kinds = ("gguf",)

    def knob_spec(self) -> EngineKnobSpec:
        return EngineKnobSpec()

    def render(self, request: EngineRenderRequest) -> EngineCommand:
        return EngineCommand(cmd="true")

    def agent_export(self, request: EngineRenderRequest) -> AgentModelInfo:
        return AgentModelInfo()


ENGINE_MODULE = DropInEngine()
'''


class _FakeInstall(ServiceInstall):
    """A stand-in for the installable the identity resolution reads."""

    def __init__(
        self,
        *,
        name: str = "fake",
        binary: Path | None = None,
        version: str | None = None,
        present: bool = True,
    ) -> None:
        self.name = name
        self._binary = binary
        self._version = version
        self._present = present

    def state(self) -> InstallState:
        return InstallState.INSTALLED if self._present else InstallState.NOT_INSTALLED

    def installed_version(self) -> str | None:
        return self._version

    def available_versions(self) -> list[InstallVersion]:
        return []

    def binary_path(self) -> Path | None:
        return self._binary

    def install(self, *, version: str | None = None) -> AcquireSession:
        raise NotImplementedError

    def uninstall(self, *, version: str | None = None) -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------


def test_discovery_finds_both_modules() -> None:
    assert known_engine_types() == ("llama-server", "radiance")


def test_engine_module_returns_the_right_instances() -> None:
    assert isinstance(engine_module("llama-server"), LlamaServerEngine)
    assert isinstance(engine_module("radiance"), RadianceEngine)


def test_unknown_engine_type_raises_and_names_the_known_types() -> None:
    with pytest.raises(UnknownEngineType) as excinfo:
        engine_module("mystery")
    message = str(excinfo.value)
    assert "mystery" in message
    assert "llama-server" in message
    assert "radiance" in message


def test_duplicate_registration_raises() -> None:
    with pytest.raises(ValueError, match="already registered"):
        register(engine_module("llama-server"))


def test_a_drop_in_module_is_discovered_and_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "drop_in.py").write_text(DROP_IN_MODULE)
    monkeypatch.setattr(
        "genesis_worker.services.llama_swap.engines.__path__",
        [*engines.__path__, str(tmp_path)],
    )

    registry = EngineRegistry()
    registry.discover()

    assert "drop-in" in registry.known_types()
    assert isinstance(registry.module("drop-in"), EngineModule)
    assert registry.errors() == {}


def test_a_broken_module_is_recorded_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "broken.py").write_text("raise RuntimeError('boom')\n")
    monkeypatch.setattr(
        "genesis_worker.services.llama_swap.engines.__path__",
        [*engines.__path__, str(tmp_path)],
    )

    registry = EngineRegistry()
    registry.discover()

    assert "broken" in registry.errors()
    assert "boom" in registry.errors()["broken"]
    assert "llama-server" in registry.known_types()


def test_the_registry_reports_the_acquisition_kinds_each_engine_accepts() -> None:
    kinds = engine_acquisition_kinds()
    assert kinds["llama-server"] == ("github_release", "docker_image")
    assert kinds["radiance"] == ("docker_image",)


# ---------------------------------------------------------------------------
# The module interface
# ---------------------------------------------------------------------------


def test_the_llama_server_module_serves_gguf_models() -> None:
    module = engine_module("llama-server")
    assert module.engine_type == "llama-server"
    assert module.model_kinds == ("gguf",)


def test_the_llama_server_knob_spec_declares_its_own_vocabulary() -> None:
    spec = engine_module("llama-server").knob_spec()
    assert spec.vocabulary("kv_cache") == ("q8_0", "q4_0")
    assert spec.knob("binary") is not None
    assert "ctx_min" in spec.names()
    assert "ctx_size" in spec.names()
    assert "spec" in spec.names()
    assert "sampling" in spec.names()


def test_the_radiance_knob_spec_declares_its_dtype_vocabulary() -> None:
    spec = engine_module("radiance").knob_spec()
    assert spec.vocabulary("kv_cache_dtype") == ("bf16", "i8", "i6r", "i4r", "fp8")
    knob = spec.knob("kv_cache_dtype")
    assert knob is not None
    assert knob.hints["i8"]
    for name in (
        "tp",
        "max_model_len",
        "max_num_seqs",
        "gpu_headroom_mib",
        "ttl_s",
        "unload_timeout_s",
        "stop_grace_s",
        "check_endpoint",
        "extra_docker_args",
        "extra_config",
    ):
        assert name in spec.names()


def test_the_llama_server_identity_follows_the_acquisition_kind() -> None:
    module = engine_module("llama-server")
    binary_record = GithubReleaseRecord(
        name="llama-server-cuda",
        repo="owner/repo",
        asset_pattern="*.tar.gz",
    )
    identity = module.resolve_identity(
        binary_record,
        _FakeInstall(binary=Path("/opt/llama-server"), version="v1"),
    )
    assert identity == EngineIdentity(
        deployment=Deployment.BINARY, ref="/opt/llama-server", version="v1"
    )

    image_record = DockerImageRecord(name="llama-server-cuda", image="ghcr.io/ggml-org/x")
    image_identity = module.resolve_identity(image_record, _FakeInstall(version="server-cuda"))
    assert image_identity == EngineIdentity(
        deployment=Deployment.CONTAINER, ref="ghcr.io/ggml-org/x:server-cuda", version="server-cuda"
    )


def test_an_uninstalled_option_has_no_identity() -> None:
    module = engine_module("llama-server")
    record = GithubReleaseRecord(name="x", repo="owner/repo", asset_pattern="*.tar.gz")
    assert module.resolve_identity(record, _FakeInstall()) is None
    assert module.resolve_identity(record, None) is None

    image_record = DockerImageRecord(name="x", image="ghcr.io/ggml-org/x")
    assert module.resolve_identity(image_record, _FakeInstall(version=None)) is None


def test_radiance_has_no_host_binary_deployment() -> None:
    module = engine_module("radiance")
    record = GithubReleaseRecord(name="x", repo="owner/repo", asset_pattern="*.tar.gz")
    assert module.resolve_identity(record, _FakeInstall(binary=Path("/opt/x"))) is None


def test_the_engine_names_the_model_kind_it_serves() -> None:
    """The UI asks the engine how to name the kind, not a table in the UI."""
    assert engine_module("llama-server").kind_label("gguf") == "GGUF"
    assert engine_module("radiance").kind_label("rad") == "radiance"


def test_the_engine_names_the_container_path_of_the_model() -> None:
    """The editor asks the engine where the model file sits in its container."""
    assert engine_module("radiance").container_model_path("model.rad") == "/models/model.rad"
    assert engine_module("llama-server").container_model_path("model.gguf") is None


def test_the_agent_export_answers_the_exporter_questions() -> None:
    module = engine_module("llama-server")
    request = engine_base.EngineRenderRequest(
        option=EngineOption(name="llama-server-cuda", engine_type="llama-server"),
        identity=EngineIdentity(deployment=Deployment.BINARY, ref="/opt/llama-server"),
        knobs={"ctx_size": 4096},
        files=engine_base.DetectedFileSet(
            main=Path("/tmp/model.gguf"),
            filename="model.gguf",
            mmproj=Path("/tmp/mmproj.gguf"),
            draft=None,
            is_mtp=False,
            weight_bytes=1,
            model_kind=ModelKind.GGUF,
        ),
        extra={"reasoning_effort": ["low", "high"]},
    )
    info = module.agent_export(request)
    assert info.context_window == 4096
    assert info.has_vision is True
    assert info.reasoning_vocabulary == ("low", "high")


def test_the_radiance_agent_export_reports_the_resolved_context_window() -> None:
    module = engine_module("radiance")
    request = engine_base.EngineRenderRequest(
        option=EngineOption(name="radiance", engine_type="radiance"),
        identity=EngineIdentity(deployment=Deployment.CONTAINER, ref="stilldeadcode/radiance"),
        knobs={"max_model_len": 32768},
    )
    info = module.agent_export(request)
    assert info.context_window == 32768
    assert info.has_vision is False


# ---------------------------------------------------------------------------
# The engine-option family
# ---------------------------------------------------------------------------


def test_the_service_builds_the_engine_option_family(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    options = svc.engine_options()
    by_name = {option.name: option for option in options}

    assert set(by_name) == {
        "llama-server-cuda",
        "llama-server-cpu",
        "llama-server-vulkan",
        "radiance",
    }
    cuda = by_name["llama-server-cuda"]
    assert cuda.engine_type == "llama-server"
    assert cuda.key == "cuda"
    assert cuda.backend == "cuda"
    assert cuda.model_kinds == ("gguf",)
    assert by_name["radiance"].engine_type == "radiance"
    assert by_name["radiance"].model_kinds == ("rad",)


def test_the_proxy_is_not_an_engine_option(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path))
    assert "llama-swap" not in {option.name for option in svc.engine_options()}


def test_the_build_options_carry_the_engine_options(tmp_path: Path) -> None:
    svc = LlamaSwapService(service_ctx(tmp_path, options={"llama_server_variant": None}))
    options = svc._build_options()  # noqa: SLF001
    # The legacy path: the framework-managed llama-server binaries are
    # not in play, so they do not enter the cascade.
    assert options.engine_options == svc._generation_engine_options()  # noqa: SLF001
    assert {option.name for option in options.engine_options} == {"radiance"}


# ---------------------------------------------------------------------------
# The scaffolding changes no rendered output
# ---------------------------------------------------------------------------


def _catalog() -> Catalog:
    return Catalog(
        root="/tmp/vault",
        generated_at="2026-01-01T00:00:00+00:00",
        content_hash="x",
        entries=[
            ModelEntry(
                name="test/foo",
                source="huggingface",
                pieces=[
                    ModelPiece(
                        role="main",
                        filename="m.gguf",
                        path=Path("/tmp/vault/test/foo/m.gguf"),
                        bytes=1_000_000_000,
                    )
                ],
                total_bytes=1_000_000_000,
                directory="/tmp/vault/test/foo",
                notes=[],
                extra={},
            )
        ],
    )


def test_the_engine_options_do_not_change_the_rendered_config(tmp_path: Path) -> None:
    recipes = Recipes.load(BUNDLED_RECIPES_PATH)
    option = EngineOption(name="llama-server-cuda", engine_type="llama-server", key="cuda")

    without = build_config(_catalog(), recipes, options=BuildOptions(repo_root=tmp_path))
    with_options = build_config(
        _catalog(),
        recipes,
        options=BuildOptions(repo_root=tmp_path, engine_options=(option,)),
    )

    assert with_options == without


def test_the_engine_option_is_a_plain_value() -> None:
    option = EngineOption(
        name="llama-server-cuda",
        engine_type="llama-server",
        key="cuda",
        backend="cuda",
        model_kinds=("gguf",),
        identity=EngineIdentity(deployment=Deployment.BINARY, ref="/opt/llama-server"),
        order=2,
    )
    assert option.order == 2
    assert option.identity is not None
    assert option.identity.deployment is Deployment.BINARY


def test_knob_values_are_read_from_the_spec() -> None:
    spec = engine_module("llama-server").knob_spec()
    values: dict[str, Any] = {"kv_cache": "q8_0"}
    assert values["kv_cache"] in spec.vocabulary("kv_cache")
