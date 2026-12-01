"""The compose start skips the pull when the images are already present (ADR-050).

A stop-all / restart-all cycle (the backup flow) must not re-check the
registry for every stack on the node — and it must not fail when the
registry is unreachable. ``docker compose up -d`` pulls only what is
missing, so the explicit pull is redundant once every rendered image is
present locally.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from genesis_worker.contracts import StartResult
from genesis_worker.tests._factories import service_ctx
from genesis_worker.utils.ports.allocator import NodePortAllocator
from genesis_worker.utils.process.docker import DockerContainer
from genesis_worker.utils.services import ComposeService, load_service_spec

_TEMPLATE = 'version: "3.8"\nservices:\n  app:\n    image: $images.app\n'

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


def _spec() -> dict[str, Any]:
    return {
        "version": 1,
        "kind": "compose",
        "name": "demo",
        "display_name": "Demo",
        "description": "demo service",
        "category": "utility",
        "capabilities": _CAPABILITIES,
        "resource_estimate": _RESOURCE,
        "compose_template": _TEMPLATE,
        "images": [{"name": "app", "repo": "example/app", "default_tag": "latest"}],
        "options": {"listen_host": {"type": "string", "default": "0.0.0.0"}},
    }


def _service(tmp_path: Path) -> ComposeService:
    path = tmp_path / "demo.yaml"
    path.write_text(yaml.safe_dump(_spec()))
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


def _record(monkeypatch: pytest.MonkeyPatch, svc: ComposeService) -> dict[str, int]:
    calls = {"pull": 0, "up": 0}

    def fake_pull(**_kwargs: Any) -> StartResult:
        calls["pull"] += 1
        return StartResult(ok=True, message="pulled")

    def fake_up(**_kwargs: Any) -> StartResult:
        calls["up"] += 1
        return StartResult(ok=True, message="up")

    monkeypatch.setattr(svc._stack, "pull", fake_pull)
    monkeypatch.setattr(svc._stack, "up", fake_up)
    return calls


def test_the_pull_is_skipped_when_every_image_is_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    calls = _record(monkeypatch, svc)
    monkeypatch.setattr(DockerContainer, "image_present", staticmethod(lambda image: True))

    result = svc.start()

    assert result.ok
    assert calls["pull"] == 0
    assert calls["up"] == 1


def test_the_pull_runs_when_an_image_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = _service(tmp_path)
    calls = _record(monkeypatch, svc)
    monkeypatch.setattr(DockerContainer, "image_present", staticmethod(lambda image: False))

    result = svc.start()

    assert result.ok
    assert calls["pull"] == 1
    assert calls["up"] == 1
