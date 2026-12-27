"""The Status page's engine section: one service-level choice per model kind.

ADR-060: the service-level engine choice is per model kind, not global.
The page offers one dropdown per kind, each listing the engine options
that serve it, shows the resolved engine and why, and warns when a CUDA
container would start without a GPU to use.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from genesis_worker import GenesisWorker
from genesis_worker.contracts import InstallState
from genesis_worker.contracts.host import GpuDevice, Hardware, HostInfo
from genesis_worker.settings import PathsSettings, Settings
from genesis_worker.utils.installables.docker_image import DockerImageInstall
from genesis_worker.utils.installables.github_release import GithubReleaseInstall

PAGE = Path(__file__).resolve().parents[1] / "services" / "llama_swap" / "ui" / "status.py"

GGUF = "Engine for GGUF models"
RAD = "Engine for radiance models"


def _make_worker(tmp_path: Path) -> GenesisWorker:
    settings = Settings(
        paths=PathsSettings(
            data_dir=tmp_path / "data",
            config_dir=tmp_path / "config",
            cache_dir=tmp_path / "cache",
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "log",
        )
    )
    return GenesisWorker(settings=settings)


@pytest.fixture(autouse=True)
def _offline_installables(monkeypatch: pytest.MonkeyPatch) -> None:
    """No registry or GitHub lookups from the page under test."""
    monkeypatch.setattr(GithubReleaseInstall, "available_versions", lambda self: [])
    monkeypatch.setattr(GithubReleaseInstall, "state", lambda self: InstallState.NOT_INSTALLED)
    monkeypatch.setattr(DockerImageInstall, "available_versions", lambda self: [])
    monkeypatch.setattr(DockerImageInstall, "state", lambda self: InstallState.NOT_INSTALLED)


@pytest.fixture(autouse=True)
def _images_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine images are pulled: the page resolves a concrete artefact."""
    monkeypatch.setattr(DockerImageInstall, "installed_version", lambda self: "server-cuda")


def _nvidia_host(*, container_runtime: bool = False) -> HostInfo:
    """A host with an NVIDIA GPU, with or without a GPU-aware container runtime."""
    return HostInfo(
        hostname="node",
        os="Linux 6.5.0-arch1-1",
        arch="x86_64",
        python="3.11.7",
        uptime_s=42,
        public_ip=None,
        tailscale_ip=None,
        hardware=Hardware(
            nvidia=True,
            nvidia_count=1,
            nvidia_driver_loaded=True,
            nvidia_runtime=container_runtime,
            nvidia_cdi=container_runtime,
            devices=(GpuDevice(vendor="nvidia", index=0, label="NVIDIA RTX 4090"),),
        ),
    )


def _open_page(tmp_path: Path, *, host: HostInfo | None = None) -> AppTest:
    at = AppTest.from_file(str(PAGE), default_timeout=30)
    at.session_state["worker"] = _make_worker(tmp_path)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def _selectbox(at: AppTest, label: str):
    for widget in at.selectbox:
        if widget.label == label:
            return widget
    raise AssertionError(f"no selectbox labelled {label!r}")


def _messages(at: AppTest) -> str:
    parts = [item.value for item in at.warning] + [item.value for item in at.error]
    parts += [item.value for item in at.success] + [item.value for item in at.info]
    parts += [item.value for item in at.caption]
    return "\n".join(parts)


def test_the_engine_section_has_one_dropdown_per_model_kind(tmp_path: Path) -> None:
    at = _open_page(tmp_path)
    assert "Engine" in [header.value for header in at.subheader]
    labels = [widget.label for widget in at.selectbox]
    assert GGUF in labels
    assert RAD in labels


def test_the_dropdown_lists_the_engine_options_with_their_shape(tmp_path: Path) -> None:
    """Each entry names the key, the engine type, the deployment and the backend."""
    at = _open_page(tmp_path)
    options = list(_selectbox(at, GGUF).options)
    assert options[0] == "auto"
    joined = "\n".join(options)
    assert "cuda — llama-server · container · cuda" in joined
    assert "cpu — llama-server · container · cpu" in joined
    assert "vulkan — llama-server · container · vulkan" in joined

    rad_options = list(_selectbox(at, RAD).options)
    assert "radiance — radiance · container · rocm" in "\n".join(rad_options)


def test_the_choice_is_per_model_kind(tmp_path: Path) -> None:
    """Choosing for the GGUF kind leaves the radiance kind alone."""
    at = _open_page(tmp_path)
    _selectbox(at, GGUF).select("cpu — llama-server · container · cpu").run()
    assert not at.exception, [e.value for e in at.exception]

    svc = at.session_state["worker"].service("llama_swap")
    assert svc.service_engine_key("gguf") == "cpu"
    assert svc.service_engine_key("rad") is None


def test_the_choice_is_persisted_in_the_service_sidecar(tmp_path: Path) -> None:
    at = _open_page(tmp_path)
    _selectbox(at, GGUF).select("cpu — llama-server · container · cpu").run()
    assert not at.exception, [e.value for e in at.exception]

    worker = at.session_state["worker"]
    values = worker.read_service_overrides("llama_swap")
    assert values["service_engine_keys"]["gguf"] == "cpu"


def test_the_resolved_engine_and_why_are_shown(tmp_path: Path) -> None:
    at = _open_page(tmp_path)
    text = _messages(at)
    assert "Resolved:" in text
    assert "the hardware affinity chose it" in text


def test_the_cuda_option_warns_when_the_host_gives_containers_no_gpu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "genesis_worker.utils.collectors.host_info.collect_host_info",
        lambda: _nvidia_host(),
    )
    at = _open_page(tmp_path)
    warnings = "\n".join(item.value for item in at.warning)
    assert "NVIDIA Container Toolkit" in warnings, warnings
    assert "exposes no NVIDIA GPU to containers" in warnings, warnings


def test_no_cuda_warning_when_the_container_runtime_is_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "genesis_worker.utils.collectors.host_info.collect_host_info",
        lambda: _nvidia_host(container_runtime=True),
    )
    at = _open_page(tmp_path)
    warnings = "\n".join(item.value for item in at.warning)
    assert "NVIDIA Container Toolkit" not in warnings, warnings


def test_the_engine_section_warns_when_no_option_is_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DockerImageInstall, "installed_version", lambda self: None)
    at = _open_page(tmp_path)
    text = "\n".join(item.value for item in at.warning)
    assert "install llama-server-cpu via the Binaries page" in text, text
