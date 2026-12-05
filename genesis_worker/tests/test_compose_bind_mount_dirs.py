"""The compose kind creates its bind-mount targets as the host user (ADR-050 §9).

``docker compose up`` creates every missing bind-mount source as
**root** — and the host user is then unable to read (or remove) what
the container writes there. The worker creates the same directories
instead, before the daemon ever sees them.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from genesis_worker.contracts import StartResult
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.ports.allocator import NodePortAllocator
from genesis_worker.utils.process.docker import DockerContainer
from genesis_worker.utils.services import ComposeService, load_service_spec

_CAPABILITIES = {
    "can_generate_config": False,
    "can_export_for_agent": False,
    "can_serve_llm": False,
    "can_serve_image": False,
    "can_train_models": False,
    "has_web_ui": True,
    "can_install": True,
}

_RESOURCE = {"vram_bytes_typical": 0, "vram_bytes_min": 0, "cpu_cores_recommended": 1}


def _spec(template: str) -> dict[str, Any]:
    return {
        "version": 1,
        "kind": "compose",
        "name": "demo",
        "display_name": "Demo",
        "description": "demo service",
        "category": "utility",
        "capabilities": _CAPABILITIES,
        "resource_estimate": _RESOURCE,
        "compose_template": template,
        "images": [{"name": "app", "repo": "example/app", "default_tag": "latest"}],
        "options": {"listen_host": {"type": "string", "default": "0.0.0.0"}},
    }


def _service(tmp_path: Path, template: str) -> ComposeService:
    path = tmp_path / "demo.yaml"
    path.write_text(yaml.safe_dump(_spec(template)))
    allocator = NodePortAllocator(
        tmp_path / "state",
        fixed_ports=lambda: set(),
        container_bindings=list,
        bind_probe=lambda port: True,
    )
    ctx = service_ctx(tmp_path, name="demo", port_allocator=allocator)
    svc = load_service_spec(path, ctx=ctx)
    assert isinstance(svc, ComposeService)
    return svc


def _record_up(
    monkeypatch: pytest.MonkeyPatch, svc: ComposeService, watch: tuple[Path, ...] = ()
) -> list[dict[str, bool]]:
    """Record what existed when ``docker compose up`` was called."""
    seen: list[dict[str, bool]] = []

    def fake_up(**_kwargs: Any) -> StartResult:
        seen.append({str(path): path.exists() for path in watch})
        return StartResult(ok=True, message="up")

    monkeypatch.setattr(svc._stack, "up", fake_up)
    monkeypatch.setattr(svc._stack, "pull", lambda **_kwargs: StartResult(ok=True, message="pull"))
    monkeypatch.setattr(DockerContainer, "image_present", staticmethod(lambda image: True))
    return seen


def test_the_bind_mount_targets_exist_before_the_stack_comes_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon must not be the one creating the service's directories."""
    data = tmp_path / "data" / "demo"
    template = (
        'version: "3.8"\n'
        "services:\n"
        "  app:\n"
        "    image: $images.app\n"
        "    volumes:\n"
        f"      - {data}:/data\n"
    )
    svc = _service(tmp_path, template)
    seen = _record_up(monkeypatch, svc, watch=(data,))

    assert not data.exists()

    result = svc.start()

    assert result.ok, result.message
    assert data.is_dir()
    # The directory existed before the daemon was asked to come up.
    assert seen == [{str(data): True}]
    # And it is the worker's, not root's.
    assert data.stat().st_uid == os.getuid()


def test_the_missing_chain_is_created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole missing chain is created — Docker creates it too."""
    nested = tmp_path / "data" / "demo" / "sub" / "deep"
    template = (
        'version: "3.8"\n'
        "services:\n"
        "  app:\n"
        "    image: $images.app\n"
        "    volumes:\n"
        f"      - {nested}:/data\n"
    )
    svc = _service(tmp_path, template)
    _record_up(monkeypatch, svc)

    svc.start()

    assert nested.is_dir()


def test_an_existing_directory_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing directory keeps its owner and its mode."""
    data = tmp_path / "data" / "demo"
    data.mkdir(parents=True)
    data.chmod(0o750)
    template = (
        'version: "3.8"\n'
        "services:\n"
        "  app:\n"
        "    image: $images.app\n"
        "    volumes:\n"
        f"      - {data}:/data\n"
    )
    svc = _service(tmp_path, template)
    _record_up(monkeypatch, svc)

    svc.start()

    assert data.stat().st_mode & 0o777 == 0o750


def test_a_named_volume_a_relative_source_and_an_interpolated_source_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a host path the worker can own is created."""
    data = tmp_path / "data" / "demo"
    template = (
        'version: "3.8"\n'
        "services:\n"
        "  app:\n"
        "    image: $images.app\n"
        "    volumes:\n"
        "      - db-data:/var/lib/postgresql/data\n"
        "      - ./relative:/relative\n"
        "      - ${DATA_DIR}/interpolated:/interpolated\n"
        f"      - {data}:/data\n"
    )
    svc = _service(tmp_path, template)
    _record_up(monkeypatch, svc)

    svc.start()

    assert data.is_dir()
    assert not (tmp_path / "relative").exists()
    assert not (tmp_path / "interpolated").exists()
    assert not (tmp_path / "db-data").exists()


def test_the_long_form_bind_mount_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The long form (``type: bind``) names the host path too."""
    data = tmp_path / "data" / "demo"
    template = (
        'version: "3.8"\n'
        "services:\n"
        "  app:\n"
        "    image: $images.app\n"
        "    volumes:\n"
        "      - type: bind\n"
        f"        source: {data}\n"
        "        target: /data\n"
    )
    svc = _service(tmp_path, template)
    _record_up(monkeypatch, svc)

    svc.start()

    assert data.is_dir()


def test_a_path_outside_the_declared_mounts_is_not_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing outside the declared mounts is created — the vault included."""
    media_vault = tmp_path / "media-vault"
    data = tmp_path / "data" / "demo"
    template = (
        'version: "3.8"\n'
        "services:\n"
        "  app:\n"
        "    image: $images.app\n"
        "    volumes:\n"
        f"      - {data}:/data\n"
    )
    svc = _service(tmp_path, template)
    _record_up(monkeypatch, svc)

    svc.start()

    assert data.is_dir()
    assert not media_vault.exists()
    assert not (tmp_path / "data" / "demo" / "extra").exists()
