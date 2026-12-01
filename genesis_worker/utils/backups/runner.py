"""The two orchestrations: a backup run and a restore run (ADR-050).

**Backup** — stop everything that was running → build the archive into
a temporary file → verify it → rename it into place → rotate → restart
in batches → write the report.

**Restore** — validate the archive → extract it beside the archives →
stop everything that was running → swap the scope entries the archive
covers (the live path moves aside, the extracted path moves in) →
restart in batches → remove the aside copies, unless a restart failed,
in which case they are kept and the report says exactly where they are.

A restore that breaks the node must not also destroy the state it was
restoring over.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..models import BackupReport
from ..state.backups import (
    BackupArchiveRecord,
    BackupBusyError,
    BackupState,
    node_backup_lock,
    read_backup_state,
    write_backup_state,
)
from .archive import build_archive, extract_archive, read_manifest, sha256_file, verify_archive
from .quiesce import ServiceHandle, restart_services, stop_services
from .rotate import archive_name, rotate_archives
from .scope import ScopeEntry

# The suffix the pre-restore copy gets. The timestamp makes two restores
# in the same minute distinguishable.
RESTORE_ASIDE_SUFFIX = ".restore-backup"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H-%M-%S")


@dataclass(frozen=True)
class BackupRunRequest:
    """Everything one backup run needs."""

    backup_dir: Path
    state_dir: Path
    entries: Sequence[ScopeEntry]
    services: Sequence[ServiceHandle]
    keep: int
    restart_batch: int
    stop_timeout_s: int
    exclude_globs: Sequence[str] = ()
    hostname: str = ""
    worker_version: str = ""


@dataclass(frozen=True)
class RestoreRunRequest:
    """Everything one restore run needs."""

    backup_dir: Path
    state_dir: Path
    archive: Path
    services: Sequence[ServiceHandle]
    restart_batch: int
    stop_timeout_s: int
    # The roots the archive's recorded source paths must sit under. A
    # restore never writes outside them.
    allowed_roots: Sequence[Path] = ()
    allow_host_mismatch: bool = False
    hostname: str = ""


def _record_run(state_dir: Path, report: BackupReport, archive: BackupArchiveRecord | None) -> None:
    """Publish the run's report and archive into the node's index.

    Called from inside the node's backup lock, so it writes directly —
    taking the lock again would deadlock against this process's own
    descriptor.
    """
    state = read_backup_state(state_dir)
    archives = list(state.archives)
    if archive is not None:
        archives = [a for a in archives if a.name != archive.name]
        archives.append(archive)
        archives.sort(key=lambda a: a.name)
    write_backup_state(
        state_dir,
        BackupState(archives=tuple(archives), last_report=report.to_dict()),
    )


def _record_run_unlocked(
    state_dir: Path, report: BackupReport, archive: BackupArchiveRecord | None
) -> None:
    """Publish a report without the lock — best effort, never raises."""
    try:
        _record_run(state_dir, report, archive)
    except (OSError, BackupBusyError):
        return


def _running(services: Sequence[ServiceHandle]) -> list[ServiceHandle]:
    """The services that are running right now, in registration order."""
    return [svc for svc in services if svc.is_running()]


def run_backup(
    request: BackupRunRequest,
    *,
    log: Callable[[str], None] = lambda _line: None,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> BackupReport:
    """Run one backup. Returns the report; never raises for a run failure."""
    started = _now_iso()
    stamp = _stamp()
    run_id = stamp
    failures: list[str] = []

    try:
        with node_backup_lock(request.state_dir, timeout_s=0.0):
            return _run_backup_locked(request, run_id, stamp, started, log, is_cancelled, failures)
    except BackupBusyError as exc:
        failures.append(str(exc))
        log(str(exc))
        report = BackupReport(
            kind="backup",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=str(exc),
            failures=tuple(failures),
        )
        _record_run_unlocked(request.state_dir, report, None)
        return report
    except Exception as exc:  # noqa: BLE001 — a failed run is a report, not a crash
        failures.append(f"{type(exc).__name__}: {exc}")
        log(f"backup failed: {exc}")
        report = BackupReport(
            kind="backup",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=str(exc),
            failures=tuple(failures),
        )
        _record_run_unlocked(request.state_dir, report, None)
        return report


def _run_backup_locked(
    request: BackupRunRequest,
    run_id: str,
    stamp: str,
    started: str,
    log: Callable[[str], None],
    is_cancelled: Callable[[], bool],
    failures: list[str],
) -> BackupReport:
    entries = list(request.entries)
    log(f"scope: {len(entries)} entries")

    running = _running(request.services)
    log(f"stopping {len(running)} service(s)")
    stop = stop_services(request.services, grace_s=request.stop_timeout_s)
    if stop.failed is not None:
        failures.append(stop.message)
        log(stop.message)
        restart = restart_services(
            [svc for svc in request.services if svc.name in stop.stopped],
            batch_size=request.restart_batch,
        )
        failures.extend(restart.failures)
        report = BackupReport(
            kind="backup",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=stop.message,
            stopped_services=stop.stopped,
            restarted_services=restart.restarted,
            failures=tuple(failures),
        )
        _record_run(request.state_dir, report, None)
        return report

    if is_cancelled():
        restart = restart_services(running, batch_size=request.restart_batch)
        failures.extend(restart.failures)
        report = BackupReport(
            kind="backup",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message="cancelled",
            stopped_services=stop.stopped,
            restarted_services=restart.restarted,
            failures=tuple(failures),
        )
        _record_run(request.state_dir, report, None)
        return report

    request.backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(request.backup_dir, 0o700)
    name = archive_name(stamp)
    final_path = request.backup_dir / name
    tmp_path = request.backup_dir / f".{name}.tmp"

    log(f"building {name}")
    try:
        built = build_archive(
            entries,
            tmp_path,
            run_id=run_id,
            hostname=request.hostname,
            worker_version=request.worker_version,
            exclude_globs=request.exclude_globs,
            created_at=started,
        )
    except Exception as exc:  # noqa: BLE001 — a failed build is a report
        tmp_path.unlink(missing_ok=True)
        failures.append(f"{type(exc).__name__}: {exc}")
        log(f"archive build failed: {exc}")
        restart = restart_services(running, batch_size=request.restart_batch)
        failures.extend(restart.failures)
        report = BackupReport(
            kind="backup",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=f"the archive could not be built: {exc}",
            stopped_services=stop.stopped,
            restarted_services=restart.restarted,
            failures=tuple(failures),
        )
        _record_run(request.state_dir, report, None)
        return report

    os.chmod(tmp_path, 0o600)
    verification = verify_archive(tmp_path, built.files)
    if not verification.ok:
        tmp_path.unlink(missing_ok=True)
        failures.extend(verification.problems)
        log(f"verification failed: {verification.problems}")
        restart = restart_services(running, batch_size=request.restart_batch)
        failures.extend(restart.failures)
        report = BackupReport(
            kind="backup",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message="the archive failed verification — nothing was rotated",
            stopped_services=stop.stopped,
            restarted_services=restart.restarted,
            failures=tuple(failures),
        )
        _record_run(request.state_dir, report, None)
        return report

    os.replace(tmp_path, final_path)
    digest = sha256_file(final_path)
    size = final_path.stat().st_size
    log(f"verified {verification.checked} file(s); archive is {size} bytes")

    deleted = rotate_archives(request.backup_dir, request.keep)
    if deleted:
        log(f"rotated out {len(deleted)} archive(s)")

    log(f"restarting {len(running)} service(s)")
    restart = restart_services(running, batch_size=request.restart_batch)
    failures.extend(restart.failures)

    record = BackupArchiveRecord(
        name=name,
        size_bytes=size,
        created_at=started,
        sha256=digest,
        verified=True,
    )
    report = BackupReport(
        kind="backup",
        ok=not failures,
        started_at=started,
        finished_at=_now_iso(),
        message=f"{len(built.files)} file(s) archived in {name}",
        archive_name=name,
        archive_path=str(final_path),
        size_bytes=size,
        file_count=len(built.files),
        verified=True,
        stopped_services=stop.stopped,
        restarted_services=restart.restarted,
        failures=tuple(failures),
    )
    _record_run(request.state_dir, report, record)
    return report


def _within_roots(path: Path, roots: Sequence[Path]) -> bool:
    """Whether ``path`` sits under one of the allowed roots."""
    if not roots:
        return True
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            resolved.relative_to(root.resolve())
        except (ValueError, OSError):
            continue
        return True
    return False


def run_restore(
    request: RestoreRunRequest,
    *,
    log: Callable[[str], None] = lambda _line: None,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> BackupReport:
    """Restore one archive. Returns the report; never raises for a run failure."""
    started = _now_iso()
    stamp = _stamp()
    failures: list[str] = []

    try:
        with node_backup_lock(request.state_dir, timeout_s=0.0):
            return _run_restore_locked(request, stamp, started, log, failures)
    except BackupBusyError as exc:
        failures.append(str(exc))
        log(str(exc))
        report = BackupReport(
            kind="restore",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=str(exc),
            failures=tuple(failures),
        )
        _record_run_unlocked(request.state_dir, report, None)
        return report
    except Exception as exc:  # noqa: BLE001 — a failed restore is a report
        failures.append(f"{type(exc).__name__}: {exc}")
        log(f"restore failed: {exc}")
        report = BackupReport(
            kind="restore",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=str(exc),
            failures=tuple(failures),
        )
        _record_run_unlocked(request.state_dir, report, None)
        return report


def _run_restore_locked(
    request: RestoreRunRequest,
    stamp: str,
    started: str,
    log: Callable[[str], None],
    failures: list[str],
) -> BackupReport:
    archive = request.archive
    try:
        manifest = read_manifest(archive)
    except ValueError as exc:
        failures.append(str(exc))
        return _failed_restore(request, started, str(exc), failures, log)

    host = str(manifest.get("hostname", ""))
    if host and request.hostname and host != request.hostname and not request.allow_host_mismatch:
        message = (
            f"the archive was taken on {host!r}, this node is {request.hostname!r} — "
            "restoring it is refused unless the host mismatch is explicitly allowed"
        )
        failures.append(message)
        return _failed_restore(request, started, message, failures, log)

    raw_scope = manifest.get("scope")
    scope_entries: list[ScopeEntry] = []
    if isinstance(raw_scope, list):
        for raw in raw_scope:
            if isinstance(raw, dict):
                scope_entries.append(ScopeEntry.from_dict(raw))

    scratch = request.backup_dir / f".restore-{stamp}"
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    log(f"extracting {archive.name}")
    try:
        extract_archive(archive, scratch)
    except Exception as exc:  # noqa: BLE001 — a failed extract is a report
        failures.append(f"{type(exc).__name__}: {exc}")
        return _failed_restore(
            request, started, f"the archive could not be extracted: {exc}", failures, log
        )

    running = _running(request.services)
    log(f"stopping {len(running)} service(s)")
    stop = stop_services(request.services, grace_s=request.stop_timeout_s)
    if stop.failed is not None:
        failures.append(stop.message)
        shutil.rmtree(scratch, ignore_errors=True)
        restart = restart_services(
            [svc for svc in request.services if svc.name in stop.stopped],
            batch_size=request.restart_batch,
        )
        failures.extend(restart.failures)
        report = BackupReport(
            kind="restore",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=stop.message,
            stopped_services=stop.stopped,
            restarted_services=restart.restarted,
            failures=tuple(failures),
        )
        _record_run(request.state_dir, report, None)
        return report

    asides: list[Path] = []
    swapped: list[str] = []
    uncovered: list[str] = []
    for entry in scope_entries:
        extracted = scratch / entry.archive_path
        if not extracted.exists():
            uncovered.append(entry.archive_path)
            continue
        if not _within_roots(entry.source, request.allowed_roots):
            uncovered.append(entry.archive_path)
            failures.append(f"{entry.archive_path}: outside the allowed roots — left alone")
            continue
        aside = entry.source.with_name(entry.source.name + f"{RESTORE_ASIDE_SUFFIX}-{stamp}")
        try:
            if entry.source.exists() or entry.source.is_symlink():
                os.replace(entry.source, aside)
                asides.append(aside)
            shutil.move(str(extracted), str(entry.source))
        except OSError as exc:
            failures.append(f"{entry.archive_path}: {exc}")
            continue
        swapped.append(entry.archive_path)

    if uncovered:
        log(f"{len(uncovered)} archive entries had no live counterpart — left alone")

    log(f"restarting {len(running)} service(s)")
    restart = restart_services(running, batch_size=request.restart_batch)
    failures.extend(restart.failures)

    kept: list[str] = []
    if restart.failures:
        kept = [str(p) for p in asides]
        if kept:
            log(f"keeping {len(kept)} pre-restore copy/copies: {kept}")
    else:
        for aside in asides:
            try:
                if aside.is_dir() and not aside.is_symlink():
                    shutil.rmtree(aside)
                else:
                    aside.unlink(missing_ok=True)
            except OSError as exc:
                failures.append(f"{aside}: {exc}")

    shutil.rmtree(scratch, ignore_errors=True)

    ok = not failures
    message = f"restored {len(swapped)} entr(y/ies) from {archive.name}"
    if not ok:
        message = "the restore finished with problems — see the failures"
    if kept:
        message = (
            "the restore finished with problems — the pre-restore copies were kept at: "
            + ", ".join(kept)
        )
    report = BackupReport(
        kind="restore",
        ok=ok,
        started_at=started,
        finished_at=_now_iso(),
        message=message,
        archive_name=archive.name,
        archive_path=str(archive),
        size_bytes=archive.stat().st_size if archive.exists() else 0,
        stopped_services=stop.stopped,
        restarted_services=restart.restarted,
        failures=tuple(failures),
        kept_copies=tuple(kept),
    )
    _record_run(request.state_dir, report, None)
    return report


def _failed_restore(
    request: RestoreRunRequest,
    started: str,
    message: str,
    failures: list[str],
    log: Callable[[str], None],
) -> BackupReport:
    log(message)
    report = BackupReport(
        kind="restore",
        ok=False,
        started_at=started,
        finished_at=_now_iso(),
        message=message,
        failures=tuple(failures),
    )
    _record_run(request.state_dir, report, None)
    return report


def list_archives(state_dir: Path, backup_dir: Path) -> list[BackupArchiveRecord]:
    """The known archives, newest first, reconciled with what is on disk."""
    state = read_backup_state(state_dir)
    out: list[BackupArchiveRecord] = []
    for record in state.archives:
        path = backup_dir / record.name
        if not path.is_file():
            continue
        out.append(record)
    return sorted(out, key=lambda a: a.name, reverse=True)


__all__ = [
    "RESTORE_ASIDE_SUFFIX",
    "BackupRunRequest",
    "RestoreRunRequest",
    "list_archives",
    "run_backup",
    "run_restore",
]
