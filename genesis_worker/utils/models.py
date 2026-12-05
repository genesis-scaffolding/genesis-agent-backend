"""Framework-level view types returned by the facade to UI and CLI consumers.

``HostInfo`` and ``Hardware`` live in :mod:`genesis_worker.contracts.host`
because they cross the framework/plugin boundary via
:class:`PluginContext`; this module holds the framework-internal
view types only.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts.service import ServiceCapabilities, ServiceCategory, ServicePort


@dataclass(frozen=True)
class SourceInfo:
    """Display view of one registered source."""

    name: str
    display_name: str
    can_acquire: bool
    is_available: bool


@dataclass(frozen=True)
class ServiceInfo:
    """Display view of one registered service."""

    name: str
    display_name: str
    capabilities: ServiceCapabilities
    category: ServiceCategory = ServiceCategory.OTHER
    description: str = ""
    canonical_name: str | None = None
    ports: tuple[ServicePort, ...] = ()


@dataclass(frozen=True)
class MachineMetrics:
    """Snapshot of system resource usage at one moment in time."""

    cpu_percent: float
    ram_used_gb: float
    ram_total_gb: float
    gpu_percent: float | None
    vram_used_gb: float | None
    vram_total_gb: float | None


# Where a knob's resolved value came from (ADR-034 — Settings page source badges).
SettingSource = str  # "default" | "dotenv" | "user_overrides" | "env" | "constructor"


@dataclass(frozen=True)
class SettingSnapshot:
    """One row of the Settings page's effective-settings table.

    ``name`` is the dotted settings key (``paths.vault_path``,
    ``sources.huggingface.local_path``). ``value`` is the resolved
    value the framework is actually using. ``source`` tells the UI
    which layer won the precedence race; the page renders a badge
    from it.
    """

    name: str
    value: Any
    source: SettingSource
    override_key: str  # the env-var form, used by the editor
    override_path: Path | None = None  # path field (None for scalars)


@dataclass(frozen=True)
class BackupArchive:
    """One stored node backup archive (ADR-050)."""

    name: str
    path: Path
    size_bytes: int
    created_at: str
    sha256: str | None = None
    verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "size_bytes": self.size_bytes,
            "created_at": self.created_at,
            "sha256": self.sha256,
            "verified": self.verified,
        }


@dataclass(frozen=True)
class BackupReport:
    """The outcome of one backup or restore run (ADR-050)."""

    kind: str  # "backup" | "restore"
    ok: bool
    started_at: str
    finished_at: str
    message: str = ""
    archive_name: str | None = None
    archive_path: str | None = None
    size_bytes: int = 0
    file_count: int = 0
    verified: bool = False
    stopped_services: tuple[str, ...] = ()
    restarted_services: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    # The pre-restore copies, kept when a restart failed. A restore that
    # breaks the node must not also destroy the state it restored over.
    kept_copies: tuple[str, ...] = ()
    # The paths the archive excluded that the restore carried over from
    # the live tree (the installed binaries, the cache, the logs).
    carried_paths: tuple[str, ...] = ()
    # The archive entries that had no live counterpart — left alone.
    uncovered: tuple[str, ...] = ()
    # The paths that are not in the archive: the build's skips plus what
    # the preflight knew would not be readable. The first
    # ``REPORTED_SKIP_LIMIT`` of them — ``skipped_count`` is the total,
    # and the manifest holds the full list.
    skipped_paths: tuple[str, ...] = ()
    skipped_count: int = 0
    # The gaps the archive itself records. A restore reads them from the
    # archive's manifest — the paths that were never archived.
    archive_skipped_paths: tuple[str, ...] = ()
    archive_skipped_count: int = 0
    # Whether the archive (or the restore) is whole — no gap at all.
    complete: bool = True
    # The ownership audit of the scope, taken before anything was
    # stopped.
    preflight: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ok": self.ok,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "message": self.message,
            "archive_name": self.archive_name,
            "archive_path": self.archive_path,
            "size_bytes": self.size_bytes,
            "file_count": self.file_count,
            "verified": self.verified,
            "stopped_services": list(self.stopped_services),
            "restarted_services": list(self.restarted_services),
            "failures": list(self.failures),
            "kept_copies": list(self.kept_copies),
            "carried_paths": list(self.carried_paths),
            "uncovered": list(self.uncovered),
            "skipped_paths": list(self.skipped_paths),
            "skipped_count": self.skipped_count,
            "archive_skipped_paths": list(self.archive_skipped_paths),
            "archive_skipped_count": self.archive_skipped_count,
            "complete": self.complete,
            "preflight": [dict(finding) for finding in self.preflight],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BackupReport:
        preflight_raw = raw.get("preflight")
        preflight: list[dict[str, Any]] = []
        if isinstance(preflight_raw, list):
            for finding in preflight_raw:
                if isinstance(finding, dict):
                    preflight.append(finding)
        return cls(
            kind=str(raw.get("kind", "")),
            ok=bool(raw.get("ok", False)),
            started_at=str(raw.get("started_at", "")),
            finished_at=str(raw.get("finished_at", "")),
            message=str(raw.get("message", "")),
            archive_name=raw.get("archive_name"),
            archive_path=raw.get("archive_path"),
            size_bytes=int(raw.get("size_bytes", 0) or 0),
            file_count=int(raw.get("file_count", 0) or 0),
            verified=bool(raw.get("verified", False)),
            stopped_services=tuple(str(s) for s in raw.get("stopped_services", []) or []),
            restarted_services=tuple(str(s) for s in raw.get("restarted_services", []) or []),
            failures=tuple(str(s) for s in raw.get("failures", []) or []),
            kept_copies=tuple(str(s) for s in raw.get("kept_copies", []) or []),
            carried_paths=tuple(str(s) for s in raw.get("carried_paths", []) or []),
            uncovered=tuple(str(s) for s in raw.get("uncovered", []) or []),
            skipped_paths=tuple(str(s) for s in raw.get("skipped_paths", []) or []),
            skipped_count=int(raw.get("skipped_count", 0) or 0),
            archive_skipped_paths=tuple(str(s) for s in raw.get("archive_skipped_paths", []) or []),
            archive_skipped_count=int(raw.get("archive_skipped_count", 0) or 0),
            complete=bool(raw.get("complete", True)),
            preflight=tuple(preflight),
        )


@dataclass(frozen=True)
class BackupJobView:
    """The on-disk state of one backup job (ADR-050).

    The job state lives on disk so a job started in the API process is
    visible in the UI process — the on-disk state is authoritative, the
    in-memory copy is a cache.
    """

    id: str
    kind: str
    state: str  # "running" | "complete" | "failed" | "cancelled"
    phase: str
    created_at: str
    updated_at: str
    pid: int = 0
    log: tuple[str, ...] = ()
    report: BackupReport | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "phase": self.phase,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "pid": self.pid,
            "log": list(self.log),
            "report": self.report.to_dict() if self.report else None,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BackupJobView:
        report_raw = raw.get("report")
        report = BackupReport.from_dict(report_raw) if isinstance(report_raw, dict) else None
        return cls(
            id=str(raw.get("id", "")),
            kind=str(raw.get("kind", "")),
            state=str(raw.get("state", "")),
            phase=str(raw.get("phase", "")),
            created_at=str(raw.get("created_at", "")),
            updated_at=str(raw.get("updated_at", "")),
            pid=int(raw.get("pid", 0) or 0),
            log=tuple(str(line) for line in raw.get("log", []) or []),
            report=report,
        )


__all__ = [
    "BackupArchive",
    "BackupJobView",
    "BackupReport",
    "MachineMetrics",
    "ServiceInfo",
    "SettingSnapshot",
    "SettingSource",
    "SourceInfo",
]
