"""Context factories for plugin tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from genesis_worker.contracts import (
    NoSecretsAccessor,
    PortAllocator,
    SecretsAccessor,
    ServiceContext,
    SourceContext,
    StartResult,
    StopResult,
)
from genesis_worker.contracts.host import HostInfo


def _dirs(root: Path) -> dict[str, Path]:
    return {
        "data_dir": root / "data",
        "config_dir": root / "config",
        "cache_dir": root / "cache",
        "state_dir": root / "state",
        "log_dir": root / "log",
    }


def source_ctx(
    root: Path | None = None,
    *,
    name: str = "test-source",
    local_path: Path | None = None,
    vault_path: Path | None = None,
    options: dict[str, Any] | None = None,
    secrets: SecretsAccessor | None = None,
    host_info: HostInfo | None = None,
) -> SourceContext:
    root = root if root is not None else (local_path or Path("."))
    resolved_local = local_path if local_path is not None else root / "vault"
    resolved_vault = vault_path if vault_path is not None else root / "vault"
    return SourceContext(
        name=name,
        repo_root=root,
        options=options or {},
        local_path=resolved_local,
        vault_path=resolved_vault,
        host_info=host_info if host_info is not None else HostInfo.empty(),
        secrets=secrets if secrets is not None else NoSecretsAccessor(),
        **_dirs(root),
    )


def service_ctx(
    root: Path,
    *,
    name: str = "test-service",
    vault_path: Path | None = None,
    media_vault_path: Path | None = None,
    options: dict[str, Any] | None = None,
    secrets: SecretsAccessor | None = None,
    host_info: HostInfo | None = None,
    port_allocator: PortAllocator | None = None,
    base_domain: str | None = None,
) -> ServiceContext:
    return ServiceContext(
        name=name,
        repo_root=root,
        vault_path=vault_path if vault_path is not None else root / "vault",
        media_vault_path=media_vault_path if media_vault_path is not None else root / "media-vault",
        options=options or {},
        host_info=host_info if host_info is not None else HostInfo.empty(),
        secrets=secrets if secrets is not None else NoSecretsAccessor(),
        port_allocator=port_allocator,
        base_domain=base_domain,
        **_dirs(root),
    )


class FakeService:
    """A service double for the backup tests — no docker, no tmux.

    Satisfies the backup subsystem's ``ServiceHandle`` protocol: the
    quiesce only ever talks to a service through ``is_running`` /
    ``stop`` / ``start`` / ``wait_ready``.
    """

    def __init__(
        self,
        name: str,
        *,
        running: bool = False,
        stop_ok: bool = True,
        start_ok: bool = True,
        ready: bool = True,
    ) -> None:
        self.name = name
        self.running = running
        self.stop_ok = stop_ok
        self.start_ok = start_ok
        self.ready = ready
        self.events: list[str] = []

    def is_running(self) -> bool:
        return self.running

    def stop(self) -> StopResult:
        self.events.append("stop")
        if not self.stop_ok:
            return StopResult(ok=False, message="refused to stop")
        self.running = False
        return StopResult(ok=True, message="stopped")

    def start(self) -> StartResult:
        self.events.append("start")
        if not self.start_ok:
            return StartResult(ok=False, message="refused to start")
        self.running = True
        return StartResult(ok=True, message="started")

    def wait_ready(self, timeout_s: float) -> bool:
        self.events.append("ready")
        return self.ready


__all__ = ["FakeService", "service_ctx", "source_ctx"]
