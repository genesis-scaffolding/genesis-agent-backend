"""The backup run over a tree the worker cannot fully read (ADR-050 §9).

A path the worker cannot read never fails the run — the operator cannot
fix a foreign-owned file from the worker — but the run is never silently
incomplete either: the report says what is missing.
"""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest

from genesis_worker.tests._factories import FakeService
from genesis_worker.utils.backups import archive as archive_module
from genesis_worker.utils.backups.archive import read_manifest
from genesis_worker.utils.backups.runner import BackupRunRequest, run_backup
from genesis_worker.utils.backups.scope import ScopeEntry


def _entry(source: Path) -> ScopeEntry:
    return ScopeEntry(kind="data", label="immich", source=source, archive_path="data/immich")


def _request(tmp_path: Path, entry: ScopeEntry, service: FakeService) -> BackupRunRequest:
    return BackupRunRequest(
        backup_dir=tmp_path / "backups",
        state_dir=tmp_path / "state",
        entries=[entry],
        services=[service],
        keep=7,
        restart_batch=2,
        stop_timeout_s=5,
        hostname="test-host",
        worker_version="0.1.0",
    )


def _block_reading(monkeypatch: pytest.MonkeyPatch, blocked: Path) -> None:
    real_open = builtins.open

    def fake_open(file, *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(file) == str(blocked):
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(archive_module, "open", fake_open, raising=False)


def test_a_run_over_an_unreadable_file_completes_and_names_the_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive is published, the report says it is incomplete."""
    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    (data / "config.json").write_bytes(b"{}")
    blocked = data / "trees.json"
    blocked.write_bytes(b"{}")
    _block_reading(monkeypatch, blocked)

    service = FakeService("immich", running=True)
    report = run_backup(_request(tmp_path, _entry(data), service))

    assert report.ok, report.failures
    assert report.complete is False
    assert "data/immich/trees.json" in report.skipped_paths
    assert "data/immich/trees.json" in report.archive_skipped_paths
    assert "incomplete" in report.message
    # The archive is published and the services are back.
    assert report.archive_name
    assert (tmp_path / "backups" / str(report.archive_name)).is_file()
    assert service.events == ["stop", "start", "ready"]


def test_a_complete_run_says_so(tmp_path: Path) -> None:
    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    (data / "config.json").write_bytes(b"{}")

    service = FakeService("immich", running=True)
    report = run_backup(_request(tmp_path, _entry(data), service))

    assert report.ok, report.failures
    assert report.complete is True
    assert report.skipped_paths == ()
    assert "incomplete" not in report.message


def test_the_run_reports_the_preflight_findings(tmp_path: Path) -> None:
    """The ownership audit is in the report — before the run, not after it."""
    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    (data / "config.json").write_bytes(b"{}")

    service = FakeService("immich", running=True)
    request = BackupRunRequest(
        backup_dir=tmp_path / "backups",
        state_dir=tmp_path / "state",
        entries=[_entry(data)],
        services=[service],
        keep=7,
        restart_batch=2,
        stop_timeout_s=5,
        hostname="test-host",
        worker_version="0.1.0",
        preflight=(
            {
                "archive_path": "data/immich/db",
                "source": str(data / "db"),
                "exists": True,
                "owner_uid": 999,
                "owner_name": "postgres",
                "mode": "0700",
                "readable": False,
                "writable": False,
                "reason": "owned by postgres (0700) — not readable by the worker",
                "remediation": 'sudo chown -R "$(id -u):$(id -g)" /data/immich/db',
            },
        ),
    )
    report = run_backup(request)

    assert report.ok, report.failures
    assert report.preflight
    assert report.preflight[0]["archive_path"] == "data/immich/db"
    # The path the preflight knew would not be readable is a gap, even
    # though the build did not have to skip it.
    assert "data/immich/db" in report.skipped_paths
    assert report.complete is False


def test_the_published_archive_records_its_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index knows what the archive does not hold."""
    from genesis_worker.utils.state.backups import read_backup_state

    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    blocked = data / "trees.json"
    blocked.write_bytes(b"{}")
    _block_reading(monkeypatch, blocked)

    service = FakeService("immich", running=True)
    report = run_backup(_request(tmp_path, _entry(data), service))

    records = read_backup_state(tmp_path / "state").archives
    assert len(records) == 1
    assert records[0].skipped_paths == ("data/immich/trees.json",)
    assert records[0].name == report.archive_name


def test_the_report_carries_a_count_and_the_first_fifty_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The manifest holds every gap; the report holds a count and the first 50.

    A tree of unreadable files would otherwise put thousands of paths
    into the report and the index.
    """
    from genesis_worker.utils.backups.runner import REPORTED_SKIP_LIMIT
    from genesis_worker.utils.state.backups import read_backup_state

    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    blocked = []
    for index in range(REPORTED_SKIP_LIMIT + 10):
        path = data / f"tree-{index:03d}.json"
        path.write_bytes(b"{}")
        blocked.append(path)

    real_open = builtins.open

    def fake_open(file, *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(file) in {str(p) for p in blocked}:
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(archive_module, "open", fake_open, raising=False)

    service = FakeService("immich", running=True)
    report = run_backup(_request(tmp_path, _entry(data), service))

    total = REPORTED_SKIP_LIMIT + 10
    # The report: the count and the first 50.
    assert report.skipped_count == total
    assert len(report.skipped_paths) == REPORTED_SKIP_LIMIT
    assert report.archive_skipped_count == total
    assert len(report.archive_skipped_paths) == REPORTED_SKIP_LIMIT
    # The message keeps the count.
    assert f"{total} path(s) could not be read" in report.message
    # The index record: the count and the first 50.
    record = read_backup_state(tmp_path / "state").archives[0]
    assert record.skipped_count == total
    assert len(record.skipped_paths) == REPORTED_SKIP_LIMIT
    # The manifest: the full list.
    archive = tmp_path / "backups" / str(report.archive_name)
    manifest = read_manifest(archive)
    assert len(manifest["skipped"]) == total
