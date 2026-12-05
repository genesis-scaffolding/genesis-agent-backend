"""The hermetic backup/restore round trip (ADR-050).

The original deliverable's minimum: a service with a SQLite database in
its data dir → back it up → mutate the database → restore → the
restored database holds the original rows.

Everything here is hermetic: a fake service (no docker, no tmux), a
tmp directory for the archive, and a SQLite file the test owns.
"""

from __future__ import annotations

import os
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
    tmp_path: Path,
    entries: list[ScopeEntry],
    services: list[FakeService],
    exclude_globs: tuple[str, ...] = (),
) -> BackupRunRequest:
    return BackupRunRequest(
        backup_dir=tmp_path / "backups",
        state_dir=tmp_path / "state",
        entries=entries,
        services=services,
        keep=7,
        restart_batch=2,
        stop_timeout_s=5,
        exclude_globs=exclude_globs,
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


def test_a_restore_does_not_delete_the_excluded_installs_tree(tmp_path: Path) -> None:
    """The reviewer's repro: the excluded ``installs/`` tree must survive.

    The archive holds what it archived; what it excluded — the
    installed binaries — was never in it, so the restore carries the
    live tree's copy over instead of dropping it with the aside.
    """
    svc, entry, _db = _service(tmp_path)
    installs = entry.source / "installs" / "demo" / "1.0.0"
    installs.mkdir(parents=True)
    binary = installs / "demo"
    binary.write_bytes(b"ELF")
    (entry.source / "config.yaml").write_text("a: 1")

    report = run_backup(
        _backup_request(tmp_path, [entry], [svc], exclude_globs=("**/installs/**",))
    )
    assert report.ok, report.failures
    archive = tmp_path / "backups" / str(report.archive_name)

    # The archive holds the data, not the binaries.
    import tarfile

    with tarfile.open(archive, "r:gz") as tar:
        names = set(tar.getnames())
    assert "data/vaultwarden/config.yaml" in names
    assert not [n for n in names if "installs" in n]

    restore = run_restore(_restore_request(tmp_path, archive, [svc]))

    assert restore.ok, restore.failures
    assert binary.is_file(), "the excluded installs tree was deleted by the restore"
    assert binary.read_bytes() == b"ELF"
    assert (entry.source / "config.yaml").read_text() == "a: 1"
    # The report names what was carried over — the loss is never silent.
    assert any("installs" in path for path in restore.carried_paths)


def _rewrite_manifest(archive: Path, mutate) -> None:
    """Rewrite the manifest inside an archive (used to craft a scope gap)."""
    import io
    import json
    import tarfile

    tmp = archive.with_name(archive.name + ".tmp")
    with tarfile.open(archive, "r:gz") as src, tarfile.open(tmp, "w:gz") as dst:
        for member in src.getmembers():
            if member.name == "manifest.json":
                handle = src.extractfile(member)
                data = json.loads(handle.read().decode()) if handle else {}
                raw = json.dumps(mutate(data)).encode()
                info = tarfile.TarInfo(member.name)
                info.size = len(raw)
                dst.addfile(info, io.BytesIO(raw))
                continue
            if member.isreg():
                handle = src.extractfile(member)
                dst.addfile(member, io.BytesIO(handle.read() if handle else b""))
                continue
            dst.addfile(member)
    tmp.replace(archive)


def test_an_archive_entry_with_no_live_counterpart_is_reported(tmp_path: Path) -> None:
    """The entries the archive does not cover are reported, not just logged."""
    svc, entry, _db = _service(tmp_path)
    report = run_backup(_backup_request(tmp_path, [entry], [svc]))
    archive = tmp_path / "backups" / str(report.archive_name)

    def add_gap(manifest: dict) -> dict:
        manifest["scope"] = list(manifest["scope"]) + [
            {
                "kind": "data",
                "label": "ghost",
                "source": str(tmp_path / "data" / "ghost"),
                "archive_path": "data/ghost",
            }
        ]
        return manifest

    _rewrite_manifest(archive, add_gap)

    restore = run_restore(_restore_request(tmp_path, archive, [svc]))

    assert "data/ghost" in restore.uncovered
    assert "data/ghost" in restore.message


def test_a_cancelled_backup_leaves_no_archive(tmp_path: Path) -> None:
    """The cancel is honoured between the phases."""
    svc, entry, _db = _service(tmp_path)
    calls = {"n": 0}

    def is_cancelled() -> bool:
        calls["n"] += 1
        return calls["n"] > 1  # cancelled after the build

    report = run_backup(
        _backup_request(tmp_path, [entry], [svc]),
        is_cancelled=is_cancelled,
    )

    assert not report.ok
    assert "cancelled" in report.message
    assert list((tmp_path / "backups").glob("backup-*.tar.gz")) == []
    # The service was stopped for the run — it must be running again.
    assert svc.events == ["stop", "start", "ready"]


def test_the_busy_path_leaves_the_index_alone(tmp_path: Path) -> None:
    """A rejected run must not write the index the in-flight run owns."""
    from genesis_worker.utils.state.backups import node_backup_lock, read_backup_state

    svc, entry, _db = _service(tmp_path)
    with node_backup_lock(tmp_path / "state", timeout_s=0.0):
        report = run_backup(_backup_request(tmp_path, [entry], [svc]))

    assert not report.ok
    assert "index was not touched" in report.message
    assert read_backup_state(tmp_path / "state").archives == ()


def test_the_index_drops_the_records_of_rotated_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index is pruned against what is on disk."""
    from genesis_worker.utils.backups import runner as runner_module
    from genesis_worker.utils.state.backups import read_backup_state

    stamps = iter(
        [
            "2026-11-23T14-30-00",
            "2026-11-23T14-31-00",
            "2026-11-23T14-32-00",
        ]
    )
    monkeypatch.setattr(runner_module, "_stamp", lambda: next(stamps))

    svc, entry, _db = _service(tmp_path)
    request = _backup_request(tmp_path, [entry], [svc])
    for _ in range(3):
        report = run_backup(request)
        assert report.ok, report.failures

    on_disk = sorted(p.name for p in (tmp_path / "backups").glob("backup-*.tar.gz"))
    assert len(on_disk) == 3
    records = read_backup_state(tmp_path / "state").archives
    assert len(records) == 3
    assert sorted(r.name for r in records) == on_disk


def test_the_index_forgets_an_archive_that_was_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record for an archive that is gone is dead weight."""
    from genesis_worker.utils.backups import runner as runner_module
    from genesis_worker.utils.state.backups import read_backup_state

    stamps = iter(["2026-11-23T14-30-00", "2026-11-23T14-31-00"])
    monkeypatch.setattr(runner_module, "_stamp", lambda: next(stamps))

    svc, entry, _db = _service(tmp_path)
    request = _backup_request(tmp_path, [entry], [svc])
    run_backup(request)
    first = tmp_path / "backups" / "backup-2026-11-23T14-30-00.tar.gz"
    assert first.is_file()
    first.unlink()

    run_backup(request)

    records = read_backup_state(tmp_path / "state").archives
    assert [r.name for r in records] == ["backup-2026-11-23T14-31-00.tar.gz"]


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


def test_a_restore_names_the_gaps_the_archive_records(tmp_path: Path) -> None:
    """An archive that skipped paths is restored with the gaps named.

    The backup could not read the postgres cluster — the restore must not
    pretend the cluster comes back.
    """
    svc, entry, _db = _service(tmp_path)
    report = run_backup(_backup_request(tmp_path, [entry], [svc]))
    archive = tmp_path / "backups" / str(report.archive_name)

    def add_gaps(manifest: dict) -> dict:
        manifest["skipped"] = [
            {
                "path": "data/vaultwarden/db",
                "source": "/data/vaultwarden/db",
                "reason": "permission denied",
            }
        ]
        manifest["complete"] = False
        return manifest

    _rewrite_manifest(archive, add_gaps)

    restore = run_restore(_restore_request(tmp_path, archive, [svc]))

    assert "data/vaultwarden/db" in restore.archive_skipped_paths
    assert "data/vaultwarden/db" in restore.message
    assert restore.complete is False


@pytest.mark.skipif(os.getuid() == 0, reason="root reads and removes a 0000 directory")
def test_a_restore_over_an_unreadable_live_path_reports_the_loss(tmp_path: Path) -> None:
    """A directory the worker cannot read is still swapped — and the loss is named.

    The rename needs the *parent*, which the worker owns, so the swap
    works. What does not work is listing the aside (the excluded paths
    are not carried over) and removing it (the copy stays on disk).
    Neither is silent.
    """
    svc, entry, _db = _service(tmp_path)
    installs = entry.source / "installs" / "demo" / "1.0.0"
    installs.mkdir(parents=True)
    (installs / "demo").write_bytes(b"ELF")

    report = run_backup(
        _backup_request(tmp_path, [entry], [svc], exclude_globs=("**/installs/**",))
    )
    archive = tmp_path / "backups" / str(report.archive_name)

    # The live tree becomes unreadable — the root-owned directory case.
    entry.source.chmod(0o000)
    try:
        restore = run_restore(_restore_request(tmp_path, archive, [svc]))
    finally:
        entry.source.chmod(0o700)

    # The swap happened: the live tree holds the archive's content.
    assert (entry.source / "vault.db").is_file()
    # The excluded paths were not carried over — and that is reported.
    assert not (entry.source / "installs").exists()
    assert restore.skipped_paths
    # The pre-restore copy could not be removed — it is named.
    assert restore.kept_copies
    kept = Path(restore.kept_copies[0])
    assert kept.is_dir()
    assert str(kept) in restore.message or any(str(kept) in f for f in restore.failures)
    # Give the copy back its permissions so the test's cleanup can
    # remove it.
    kept.chmod(0o700)


def _block_listing(monkeypatch: pytest.MonkeyPatch, fragment: str) -> None:
    """Make ``scandir`` fail for every path whose name holds ``fragment``.

    The permission error is simulated, so the case holds whoever runs
    the suite — the pre-restore copy is created by the restore, and its
    name carries a timestamp the test does not know.
    """
    real_scandir = os.scandir

    def fake_scandir(path=".", *args, **kwargs):  # type: ignore[no-untyped-def]
        if fragment in str(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", fake_scandir)


def test_a_restore_over_an_unlistable_live_path_reports_the_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The carry-over loss is reported — whoever runs the suite.

    The pre-restore copy cannot be listed, so the excluded paths in it
    are not carried over. The loss is named; it is never silent.

    (The copy's *removal* is a different matter: ``shutil.rmtree``
    lists by file descriptor, which the simulated listing error does
    not reach. The permission-based case above covers the copy being
    kept, where the directory really cannot be read.)
    """
    svc, entry, _db = _service(tmp_path)
    installs = entry.source / "installs" / "demo" / "1.0.0"
    installs.mkdir(parents=True)
    (installs / "demo").write_bytes(b"ELF")

    report = run_backup(
        _backup_request(tmp_path, [entry], [svc], exclude_globs=("**/installs/**",))
    )
    archive = tmp_path / "backups" / str(report.archive_name)

    # The pre-restore copy cannot be listed — the root-owned directory
    # case, simulated so the test holds as root too.
    _block_listing(monkeypatch, RESTORE_ASIDE_SUFFIX)

    restore = run_restore(_restore_request(tmp_path, archive, [svc]))

    # The swap happened: the live tree holds the archive's content.
    assert (entry.source / "vault.db").is_file()
    # The excluded paths were not carried over — and that is reported.
    assert not (entry.source / "installs").exists()
    assert restore.skipped_paths
    assert restore.skipped_count == len(restore.skipped_paths)
    assert restore.complete is False
