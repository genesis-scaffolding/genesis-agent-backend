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
from typing import Any

from ..models import BackupReport
from ..state.backups import (
    BackupArchiveRecord,
    BackupBusyError,
    BackupState,
    node_backup_lock,
    read_backup_state,
    write_backup_state,
)
from .archive import (
    SkippedPath,
    build_archive,
    excluded_paths_under,
    extract_archive,
    read_manifest,
    sha256_file,
    verify_archive,
)
from .preflight import audit_scope
from .quiesce import ServiceHandle, restart_services, stop_services
from .rotate import archive_name, rotate_archives
from .scope import ScopeEntry

# The suffix the pre-restore copy gets. The timestamp makes two restores
# in the same minute distinguishable.
RESTORE_ASIDE_SUFFIX = ".restore-backup"

# The manifest carries every skipped path; the report and the index
# record carry a count plus the first 50. A tree of unreadable files
# would otherwise put thousands of paths into the report.
REPORTED_SKIP_LIMIT = 50

# How many paths a report's message names inline. The count is the
# message's subject; the list is the illustration.
_MESSAGE_PATH_LIMIT = 10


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
    # The ownership audit of the scope, taken before anything is
    # stopped. Empty means "audit it here".
    preflight: Sequence[dict[str, Any]] = ()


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
    # The ownership audit of the scope, taken before anything is
    # touched.
    preflight: Sequence[dict[str, Any]] = ()


def _record_run(
    state_dir: Path,
    report: BackupReport,
    archive: BackupArchiveRecord | None,
    backup_dir: Path | None = None,
) -> None:
    """Publish the run's report and archive into the node's index.

    Called from inside the node's backup lock, so it writes directly —
    taking the lock again would deadlock against this process's own
    descriptor.

    The index is pruned against what is on disk: a record for an
    archive that has been rotated away is dead weight, and the YAML
    would grow forever.
    """
    state = read_backup_state(state_dir)
    archives = list(state.archives)
    if archive is not None:
        archives = [a for a in archives if a.name != archive.name]
        archives.append(archive)
    if backup_dir is not None:
        archives = [a for a in archives if (backup_dir / a.name).is_file()]
    archives.sort(key=lambda a: a.name)
    write_backup_state(
        state_dir,
        BackupState(archives=tuple(archives), last_report=report.to_dict()),
    )


def _record_run_best_effort(
    state_dir: Path, report: BackupReport, archive: BackupArchiveRecord | None
) -> None:
    """Publish a report under the lock — best effort, never raises.

    Used on the failure paths, where the lock is already free: taking
    it here keeps the index's read-modify-write exclusive.
    """
    try:
        with node_backup_lock(state_dir, timeout_s=1.0):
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
        # Another run holds the node's backup lock: the index belongs to
        # that run. Writing it here would be a read-modify-write outside
        # the lock and could drop its archive record — so the index is
        # left alone and the report lives in the job's own state.
        failures.append(str(exc))
        log(str(exc))
        return BackupReport(
            kind="backup",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=f"{exc} — the node's backup index was not touched",
            failures=tuple(failures),
        )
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
        _record_run_best_effort(request.state_dir, report, None)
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

    # The preflight runs before anything is stopped: it says which
    # paths the worker cannot read, so the operator learns it from the
    # report and not from a failed archive.
    preflight = list(request.preflight) or [
        audit.to_dict() for audit in audit_scope(entries, exclude_globs=request.exclude_globs)
    ]
    for finding in preflight:
        reason = str(finding.get("reason", ""))
        if reason:
            log(f"preflight: {finding.get('archive_path', '')} — {reason}")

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
            preflight=tuple(preflight),
        )
        _record_run(request.state_dir, report, None, request.backup_dir)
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
            preflight=tuple(preflight),
        )
        _record_run(request.state_dir, report, None, request.backup_dir)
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
            preflight=tuple(preflight),
        )
        _record_run(request.state_dir, report, None, request.backup_dir)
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
            preflight=tuple(preflight),
        )
        _record_run(request.state_dir, report, None, request.backup_dir)
        return report

    if is_cancelled():
        # The build itself is not interruptible; the cancel lands here,
        # before the archive is published.
        tmp_path.unlink(missing_ok=True)
        log("cancelled — the archive was discarded")
        restart = restart_services(running, batch_size=request.restart_batch)
        failures.extend(restart.failures)
        report = BackupReport(
            kind="backup",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message="cancelled — the archive was discarded",
            stopped_services=stop.stopped,
            restarted_services=restart.restarted,
            failures=tuple(failures),
            preflight=tuple(preflight),
        )
        _record_run(request.state_dir, report, None, request.backup_dir)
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

    gaps = _archive_gaps(built.skipped, preflight)
    archive_gaps = [str(item.path) for item in built.skipped]
    record = BackupArchiveRecord(
        name=name,
        size_bytes=size,
        created_at=started,
        sha256=digest,
        verified=True,
        skipped_paths=tuple(archive_gaps[:REPORTED_SKIP_LIMIT]),
        skipped_count=len(archive_gaps),
    )
    report = BackupReport(
        kind="backup",
        ok=not failures,
        started_at=started,
        finished_at=_now_iso(),
        message=_backup_message(len(built.files), name, entries, gaps),
        archive_name=name,
        archive_path=str(final_path),
        size_bytes=size,
        file_count=len(built.files),
        verified=True,
        stopped_services=stop.stopped,
        restarted_services=restart.restarted,
        failures=tuple(failures),
        skipped_paths=tuple(gaps[:REPORTED_SKIP_LIMIT]),
        skipped_count=len(gaps),
        archive_skipped_paths=tuple(archive_gaps[:REPORTED_SKIP_LIMIT]),
        archive_skipped_count=len(archive_gaps),
        complete=not gaps,
        preflight=tuple(preflight),
    )
    _record_run(request.state_dir, report, record, request.backup_dir)
    return report


def _archive_gaps(skipped: Sequence[SkippedPath], preflight: Sequence[dict[str, Any]]) -> list[str]:
    """The paths that are not in the archive.

    The build's skips are the truth about what is missing; the
    preflight's unreadable paths are what it knew before the run. The
    union is what the operator is told.
    """
    gaps = {str(item.path) for item in skipped}
    for finding in preflight:
        if not finding.get("readable", True):
            gaps.add(str(finding.get("archive_path", "")))
    return sorted(path for path in gaps if path)


def _backup_message(
    file_count: int,
    name: str,
    entries: Sequence[ScopeEntry],
    gaps: Sequence[str] = (),
) -> str:
    """The report's one-liner — it names the extras the archive carries."""
    message = f"{file_count} file(s) archived in {name}"
    extras = [e.label for e in entries if e.kind == "extra"]
    if extras:
        message += (
            f"; {len(extras)} extra path(s) included ({', '.join(extras)}) — "
            "restoring the archive replaces their content too"
        )
    if gaps:
        message += (
            f"; {len(gaps)} path(s) could not be read and were not archived — "
            "the archive is incomplete"
        )
    return message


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
            return _run_restore_locked(request, stamp, started, log, is_cancelled, failures)
    except BackupBusyError as exc:
        # Another run holds the node's backup lock: the index belongs to
        # that run — writing it here could drop its archive record.
        failures.append(str(exc))
        log(str(exc))
        return BackupReport(
            kind="restore",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message=f"{exc} — the node's backup index was not touched",
            failures=tuple(failures),
        )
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
        _record_run_best_effort(request.state_dir, report, None)
        return report


def _run_restore_locked(
    request: RestoreRunRequest,
    stamp: str,
    started: str,
    log: Callable[[str], None],
    is_cancelled: Callable[[], bool],
    failures: list[str],
) -> BackupReport:
    archive = request.archive
    try:
        manifest = read_manifest(archive)
    except (TypeError, ValueError) as exc:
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
        _record_run(request.state_dir, report, None, request.backup_dir)
        return report

    if is_cancelled():
        shutil.rmtree(scratch, ignore_errors=True)
        log("cancelled — nothing was swapped")
        restart = restart_services(running, batch_size=request.restart_batch)
        failures.extend(restart.failures)
        report = BackupReport(
            kind="restore",
            ok=False,
            started_at=started,
            finished_at=_now_iso(),
            message="cancelled — nothing was swapped",
            stopped_services=stop.stopped,
            restarted_services=restart.restarted,
            failures=tuple(failures),
        )
        _record_run(request.state_dir, report, None, request.backup_dir)
        return report

    # The paths the archive excluded are not in it: they are carried over
    # from the live tree during the swap, so the installed binaries (the
    # ``**/installs/**`` exclusion) survive the restore.
    exclude_globs = [str(g) for g in (manifest.get("exclude_globs") or [])]
    # The gaps the archive records: the paths the backup could not read.
    # They are named in the report — a restore never silently replaces
    # live data with an archive that is missing part of it.
    archive_gaps = _manifest_gaps(manifest)

    asides: list[Path] = []
    swapped: list[str] = []
    uncovered: list[str] = []
    carried: list[str] = []
    unreadable: list[str] = []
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
            # Put the live tree back — a half-swapped entry is worse than
            # an untouched one.
            if aside.exists() and not entry.source.exists():
                try:
                    os.replace(aside, entry.source)
                    asides.remove(aside)
                except OSError:
                    pass
            continue
        swapped.append(entry.archive_path)
        carried.extend(
            _carry_over_excluded(
                aside,
                entry.source,
                entry.archive_path,
                exclude_globs,
                on_skip=lambda relative, reason, path=entry.archive_path: unreadable.append(
                    f"{path}/{relative}".rstrip("/")
                ),
            )
        )

    if uncovered:
        log(f"{len(uncovered)} archive entries had no live counterpart — left alone")
    if carried:
        log(f"carried over {len(carried)} path(s) the archive excluded")
    if archive_gaps:
        log(f"the archive is missing {len(archive_gaps)} path(s) — they will not come back")
    if unreadable:
        log(f"{len(unreadable)} excluded path(s) could not be carried over — not readable")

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
                # The copy could not be removed (the worker cannot write
                # in it): it stays on disk, and the report names it.
                failures.append(f"{aside}: {exc}")
                kept.append(str(aside))

    shutil.rmtree(scratch, ignore_errors=True)

    ok = not failures
    message = f"restored {len(swapped)} entr(y/ies) from {archive.name}"
    if uncovered:
        message += (
            f"; {len(uncovered)} archive entry/entries had no live counterpart — left alone: "
            + ", ".join(uncovered)
        )
    if carried:
        message += f"; {len(carried)} excluded path(s) carried over from the live tree"
    if not ok:
        message = "the restore finished with problems — see the failures"
    if kept:
        message = (
            "the restore finished with problems — the pre-restore copies were kept at: "
            + ", ".join(kept)
        )
    # The gaps are named whatever else happened: the archive is missing
    # these paths and they do not come back.
    if archive_gaps:
        message += (
            f"; the archive is missing {len(archive_gaps)} path(s) — they were never "
            "archived: " + ", ".join(archive_gaps[:_MESSAGE_PATH_LIMIT])
        )
    if unreadable:
        message += f"; {len(unreadable)} excluded path(s) could not be carried over — not readable"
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
        carried_paths=tuple(carried),
        uncovered=tuple(uncovered),
        skipped_paths=tuple(unreadable[:REPORTED_SKIP_LIMIT]),
        skipped_count=len(unreadable),
        archive_skipped_paths=tuple(archive_gaps[:REPORTED_SKIP_LIMIT]),
        archive_skipped_count=len(archive_gaps),
        complete=not archive_gaps and not unreadable,
        preflight=tuple(request.preflight),
    )
    _record_run(request.state_dir, report, None, request.backup_dir)
    return report


def _manifest_gaps(manifest: dict[str, Any]) -> list[str]:
    """The paths an archive records as skipped — its gaps."""
    raw = manifest.get("skipped")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            path = str(item.get("path", ""))
        else:
            path = str(item)
        if path:
            out.append(path)
    return out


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
    _record_run(request.state_dir, report, None, request.backup_dir)
    return report


def _carry_over_excluded(
    aside: Path,
    live: Path,
    archive_path: str,
    exclude_globs: Sequence[str],
    *,
    on_skip: Callable[[str, str], None] | None = None,
) -> list[str]:
    """Move the paths the archive excluded from the aside copy into the live tree.

    The archive holds what it archived; what it excluded — the installed
    binaries (``**/installs/**``), the cache, the logs — was never in
    it, so the live tree's copy is carried over instead of being
    dropped with the aside. Without this a restore would leave a uv
    service with no binary at all.

    An aside the worker cannot read is reported through ``on_skip``:
    the excluded paths in it are not carried over, and the loss must not
    be silent.
    """
    if not exclude_globs:
        return []
    carried: list[str] = []
    for rel, is_dir in excluded_paths_under(aside, archive_path, exclude_globs, on_skip=on_skip):
        source = aside / rel
        target = live / rel
        if not source.exists() and not source.is_symlink():
            continue
        if target.exists() or target.is_symlink():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        except OSError:
            continue
        carried.append(f"{archive_path}/{rel}{'/' if is_dir else ''}")
    return carried


__all__ = [
    "RESTORE_ASIDE_SUFFIX",
    "BackupRunRequest",
    "RestoreRunRequest",
    "run_backup",
    "run_restore",
]
