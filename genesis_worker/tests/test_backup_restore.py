"""The hermetic backup/restore round trip (ADR-050).

The original deliverable's minimum: a service with a SQLite database in
its data dir → back it up → mutate the database → restore → the
restored database holds the original rows.

Everything here is hermetic: a fake service (no docker, no tmux), a
tmp directory for the archive, and a SQLite file the test owns.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from genesis_worker import GenesisWorker
from genesis_worker.settings import PathsSettings, Settings
from genesis_worker.tests._factories import FakeService
from genesis_worker.utils.backups.runner import (
    RESTORE_ASIDE_SUFFIX,
    BackupRunRequest,
    RestoreRunRequest,
    run_backup,
    run_restore,
)
from genesis_worker.utils.backups.scope import ScopeEntry


def _rows(db: Path) -> list[str]:
    con = sqlite3.connect(db)
    try:
        return [str(row[0]) for row in con.execute("select name from pw order by name")]
    finally:
        con.close()


def _seed(db: Path, names: list[str]) -> None:
    con = sqlite3.connect(db)
    try:
        con.execute("create table if not exists pw (name text)")
        for name in names:
            con.execute("insert into pw (name) values (?)", (name,))
        con.commit()
    finally:
        con.close()


def _service(tmp_path: Path, name: str = "vaultwarden") -> tuple[FakeService, ScopeEntry, Path]:
    """A fake service whose data dir holds a SQLite database."""
    data = tmp_path / "data" / name
    data.mkdir(parents=True)
    db = data / "vault.db"
    _seed(db, ["one"])
    svc = FakeService(name, running=True)
    entry = ScopeEntry(kind="data", label=name, source=data, archive_path=f"data/{name}")
    return svc, entry, db


def _backup_request(
    tmp_path: Path, entries: list[ScopeEntry], services: list[FakeService]
) -> BackupRunRequest:
    return BackupRunRequest(
        backup_dir=tmp_path / "backups",
        state_dir=tmp_path / "state",
        entries=entries,
        services=services,
        keep=7,
        restart_batch=2,
        stop_timeout_s=5,
        hostname="test-host",
        worker_version="0.1.0",
    )


def _restore_request(
    tmp_path: Path, archive: Path, services: list[FakeService]
) -> RestoreRunRequest:
    return RestoreRunRequest(
        backup_dir=tmp_path / "backups",
        state_dir=tmp_path / "state",
        archive=archive,
        services=services,
        restart_batch=2,
        stop_timeout_s=5,
        allowed_roots=(tmp_path / "data", tmp_path / "config", tmp_path / "state"),
        hostname="test-host",
    )


def test_the_round_trip_restores_the_original_rows(tmp_path: Path) -> None:
    svc, entry, db = _service(tmp_path)
    report = run_backup(_backup_request(tmp_path, [entry], [svc]))
    assert report.ok, report.failures
    archive = tmp_path / "backups" / str(report.archive_name)
    assert archive.is_file()

    _seed(db, ["two"])
    assert _rows(db) == ["one", "two"]

    restore = run_restore(_restore_request(tmp_path, archive, [svc]))
    assert restore.ok, restore.failures
    assert _rows(db) == ["one"]


def test_the_backup_stops_and_restarts_the_service(tmp_path: Path) -> None:
    svc, entry, _db = _service(tmp_path)
    run_backup(_backup_request(tmp_path, [entry], [svc]))
    assert svc.events == ["stop", "start", "ready"]


def test_the_swap_moves_the_live_dir_aside_and_removes_it_on_success(
    tmp_path: Path,
) -> None:
    svc, entry, db = _service(tmp_path)
    report = run_backup(_backup_request(tmp_path, [entry], [svc]))
    archive = tmp_path / "backups" / str(report.archive_name)

    _seed(db, ["two"])
    restore = run_restore(_restore_request(tmp_path, archive, [svc]))

    assert restore.ok, restore.failures
    assert not restore.kept_copies
    # The pre-restore copy is gone; nothing named ``.restore-backup-``
    # is left behind.
    leftovers = list(entry.source.parent.glob(f"*{RESTORE_ASIDE_SUFFIX}*"))
    assert leftovers == []


def test_a_failed_restart_keeps_the_pre_restore_copy(tmp_path: Path) -> None:
    svc, entry, db = _service(tmp_path)
    report = run_backup(_backup_request(tmp_path, [entry], [svc]))
    archive = tmp_path / "backups" / str(report.archive_name)

    _seed(db, ["two"])
    broken = FakeService("vaultwarden", running=True, ready=False)
    restore = run_restore(_restore_request(tmp_path, archive, [broken]))

    assert not restore.ok
    assert restore.kept_copies, "the pre-restore copy must be kept"
    kept = Path(restore.kept_copies[0])
    assert kept.is_dir()
    assert kept.name.startswith("vaultwarden" + RESTORE_ASIDE_SUFFIX)
    # The copy holds the state the restore replaced.
    assert _rows(kept / "vault.db") == ["one", "two"]
    # And the report says where it is.
    assert str(kept) in restore.message or any(str(kept) in f for f in restore.failures)


def test_the_restore_refuses_an_archive_from_another_host(tmp_path: Path) -> None:
    svc, entry, _db = _service(tmp_path)
    report = run_backup(_backup_request(tmp_path, [entry], [svc]))
    archive = tmp_path / "backups" / str(report.archive_name)

    request = _restore_request(tmp_path, archive, [svc])
    other_host = RestoreRunRequest(
        backup_dir=request.backup_dir,
        state_dir=request.state_dir,
        archive=request.archive,
        services=request.services,
        restart_batch=request.restart_batch,
        stop_timeout_s=request.stop_timeout_s,
        allowed_roots=request.allowed_roots,
        hostname="another-host",
    )
    restore = run_restore(other_host)
    assert not restore.ok
    assert "another-host" in restore.message


def test_the_host_mismatch_can_be_allowed(tmp_path: Path) -> None:
    svc, entry, db = _service(tmp_path)
    report = run_backup(_backup_request(tmp_path, [entry], [svc]))
    archive = tmp_path / "backups" / str(report.archive_name)

    request = _restore_request(tmp_path, archive, [svc])
    other_host = RestoreRunRequest(
        backup_dir=request.backup_dir,
        state_dir=request.state_dir,
        archive=request.archive,
        services=request.services,
        restart_batch=request.restart_batch,
        stop_timeout_s=request.stop_timeout_s,
        allowed_roots=request.allowed_roots,
        allow_host_mismatch=True,
        hostname="another-host",
    )
    restore = run_restore(other_host)
    assert restore.ok, restore.failures
    assert _rows(db) == ["one"]


def test_the_restore_refuses_without_an_explicit_confirmation(tmp_path: Path) -> None:
    """The facade is the gate — the confirmation is not optional."""
    settings = Settings(
        paths=PathsSettings(
            data_dir=tmp_path / "data",
            config_dir=tmp_path / "config",
            cache_dir=tmp_path / "cache",
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "log",
        )
    )
    worker = GenesisWorker(settings=settings)
    with pytest.raises(ValueError):
        worker.start_restore("backup-2026-11-23T14-30-00.tar.gz", confirm=False)


def test_the_restore_refuses_an_unknown_archive(tmp_path: Path) -> None:
    settings = Settings(
        paths=PathsSettings(
            data_dir=tmp_path / "data",
            config_dir=tmp_path / "config",
            cache_dir=tmp_path / "cache",
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "log",
        )
    )
    worker = GenesisWorker(settings=settings)
    with pytest.raises(ValueError):
        worker.start_restore("backup-does-not-exist.tar.gz", confirm=True)
