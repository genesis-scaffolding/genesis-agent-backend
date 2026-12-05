"""Quiescing the node: stop-all, then a batched restart (ADR-050).

The stop is node-wide — a backup is not zero-downtime (the accepted
limitation), so every service that was **running** is stopped before
the archive is built and restarted after it. A service the operator had
deliberately stopped stays stopped: only the ones that were running
are touched, and only those are restarted.

The restart is batched: ``restart_batch`` services start at a time,
and each batch is given until it reports ready before the next one
starts. "In batches so the underlying server is not overwhelmed" means
batches that do not overlap, not batches fired in quick succession.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ...contracts import StartResult, StopResult


@runtime_checkable
class ServiceHandle(Protocol):
    """The lifecycle surface the quiesce needs.

    ``InferenceService`` satisfies this structurally, and so does a
    test double — the backup subsystem never reaches behind a service's
    own kind-specific lifecycle.
    """

    @property
    def name(self) -> str: ...

    def is_running(self) -> bool: ...

    def stop(self) -> StopResult: ...

    def start(self) -> StartResult: ...

    def wait_ready(self, timeout_s: float) -> bool: ...


@dataclass(frozen=True)
class StopOutcome:
    """Which services were stopped, and whether the stop succeeded."""

    stopped: tuple[str, ...] = ()
    failed: str | None = None
    message: str = ""


@dataclass(frozen=True)
class RestartOutcome:
    """Which services came back, and which did not."""

    restarted: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()


def stop_services(
    services: Sequence[ServiceHandle],
    *,
    grace_s: float,
    poll_s: float = 0.2,
) -> StopOutcome:
    """Stop every running service, in reverse registration order.

    A service that refuses to stop aborts the sequence: the caller
    restarts the ones already stopped and reports the failure. The
    grace period is the budget the service gets to actually go down
    after its own ``stop()`` returned.
    """
    stopped: list[str] = []
    for svc in reversed(list(services)):
        if not svc.is_running():
            continue
        result = svc.stop()
        if not result.ok:
            return StopOutcome(
                stopped=tuple(stopped),
                failed=svc.name,
                message=f"{svc.name} did not stop: {result.message}",
            )
        deadline = time.monotonic() + max(grace_s, 0.0)
        while svc.is_running() and time.monotonic() < deadline:
            time.sleep(poll_s)
        if svc.is_running():
            return StopOutcome(
                stopped=tuple(stopped),
                failed=svc.name,
                message=(
                    f"{svc.name} is still running {grace_s:.0f}s after its stop — "
                    "the run was aborted"
                ),
            )
        stopped.append(svc.name)
    return StopOutcome(stopped=tuple(stopped))


def restart_services(
    services: Sequence[ServiceHandle],
    *,
    batch_size: int,
    ready_timeout_s: float = 60.0,
) -> RestartOutcome:
    """Start the services in batches, waiting for each batch to report ready.

    A service that fails to start is recorded and the next batch still
    runs: one broken service must not strand the rest of the node.
    """
    batch = max(1, batch_size)
    restarted: list[str] = []
    failures: list[str] = []
    failed_names: set[str] = set()
    pending = list(services)
    for start in range(0, len(pending), batch):
        chunk = pending[start : start + batch]
        for svc in chunk:
            result = svc.start()
            if not result.ok:
                failures.append(f"{svc.name}: {result.message}")
                failed_names.add(svc.name)
                continue
            restarted.append(svc.name)
        for svc in chunk:
            if svc.name in failed_names:
                continue
            try:
                ready = svc.wait_ready(ready_timeout_s)
            except Exception as exc:  # noqa: BLE001 — a probe failure is a failure
                failures.append(f"{svc.name}: readiness probe failed: {exc}")
                failed_names.add(svc.name)
                continue
            if not ready:
                failures.append(f"{svc.name}: did not become ready within {ready_timeout_s:.0f}s")
                failed_names.add(svc.name)
    return RestartOutcome(restarted=tuple(restarted), failures=tuple(failures))


__all__ = [
    "RestartOutcome",
    "ServiceHandle",
    "StopOutcome",
    "restart_services",
    "stop_services",
]
