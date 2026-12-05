"""The backup endpoints (ADR-050).

Hermetic: an isolated ``state_dir`` per test, the module-level worker
singleton reset, and the services' lifecycle stubbed out — the routes
are about wiring, not about docker.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from genesis_worker import GenesisWorker
from genesis_worker.api import deps
from genesis_worker.api.app import create_app
from genesis_worker.settings import PathsSettings, Settings
from genesis_worker.utils.backups.job import write_job
from genesis_worker.utils.config_overrides import backup_settings_path
from genesis_worker.utils.models import BackupJobView


@pytest.fixture
def worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[GenesisWorker, None, None]:
    settings = Settings(
        paths=PathsSettings(
            data_dir=tmp_path / "data",
            config_dir=tmp_path / "config",
            cache_dir=tmp_path / "cache",
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "log",
            vault_path=tmp_path / "vault",
        )
    )
    w = GenesisWorker(settings=settings)
    # No service lifecycle in a route test — the quiesce is covered by
    # its own tests.
    monkeypatch.setattr(w, "_backup_handles", list)
    deps._worker = w
    yield w
    deps._worker = None


@pytest.fixture
def client(worker: GenesisWorker) -> Generator[TestClient, None, None]:
    app = create_app()
    with TestClient(app) as c:
        yield c


def _archive(worker: GenesisWorker, name: str = "backup-2026-11-23T14-30-00.tar.gz") -> Path:
    path = worker.backup_path()
    path.mkdir(parents=True, exist_ok=True)
    archive = path / name
    archive.write_bytes(b"not-a-real-archive")
    return archive


# --- GET /v1/backups ---------------------------------------------------------


def test_backup_status_reports_the_settings_and_the_archives(client: TestClient) -> None:
    r = client.get("/v1/backups")
    assert r.status_code == 200
    body = r.json()
    assert body["settings"]["keep"] == 7
    assert body["settings"]["restart_batch"] == 2
    assert body["settings"]["stop_timeout_s"] == 30
    assert body["archives"] == []
    assert body["last_report"] is None
    assert body["job"] is None


def test_backup_status_lists_the_stored_archives(client: TestClient, worker: GenesisWorker) -> None:
    _archive(worker)
    r = client.get("/v1/backups")
    assert r.status_code == 200
    archives = r.json()["archives"]
    assert len(archives) == 1
    assert archives[0]["name"] == "backup-2026-11-23T14-30-00.tar.gz"
    assert archives[0]["size_bytes"] > 0


# --- GET /v1/backups/archives ------------------------------------------------


def test_the_archive_list(client: TestClient, worker: GenesisWorker) -> None:
    _archive(worker)
    r = client.get("/v1/backups/archives")
    assert r.status_code == 200
    assert [a["name"] for a in r.json()] == ["backup-2026-11-23T14-30-00.tar.gz"]


# --- GET /v1/backups/archives/{name}/download --------------------------------


def test_the_download_serves_the_archive_bytes(client: TestClient, worker: GenesisWorker) -> None:
    archive = _archive(worker)
    r = client.get("/v1/backups/archives/backup-2026-11-23T14-30-00.tar.gz/download")
    assert r.status_code == 200
    assert r.content == archive.read_bytes()
    assert r.headers["content-type"] == "application/gzip"


def test_the_download_of_an_unknown_archive_is_404(client: TestClient) -> None:
    r = client.get("/v1/backups/archives/nope.tar.gz/download")
    assert r.status_code == 404


def test_the_download_refuses_a_path_that_escapes(client: TestClient) -> None:
    r = client.get("/v1/backups/archives/..%2F..%2Fetc%2Fpasswd/download")
    assert r.status_code == 404


# --- POST /v1/backups --------------------------------------------------------


def test_starting_a_backup_returns_202_and_a_job_id(client: TestClient) -> None:
    r = client.post("/v1/backups", json={})
    assert r.status_code == 202
    assert r.json()["job_id"]


def test_starting_a_backup_while_a_run_is_in_flight_is_409(
    client: TestClient, worker: GenesisWorker
) -> None:
    write_job(
        worker.settings.paths.state_dir,
        BackupJobView(
            id="inflight",
            kind="backup",
            state="running",
            phase="building",
            created_at="2026-11-23T14:30:00+00:00",
            updated_at="2026-11-23T14:30:00+00:00",
            pid=os.getpid(),
        ),
    )
    r = client.post("/v1/backups", json={})
    assert r.status_code == 409
    assert "already in flight" in r.json()["detail"]


# --- POST /v1/backups/restore ------------------------------------------------


def test_the_restore_refuses_without_a_confirmation(
    client: TestClient, worker: GenesisWorker
) -> None:
    _archive(worker)
    r = client.post("/v1/backups/restore", json={"archive": "backup-2026-11-23T14-30-00.tar.gz"})
    assert r.status_code == 409
    assert "confirmation" in r.json()["detail"]


def test_the_restore_of_an_unknown_archive_is_404(client: TestClient) -> None:
    r = client.post("/v1/backups/restore", json={"archive": "nope.tar.gz", "confirm": True})
    assert r.status_code == 404


def test_the_restore_returns_202_and_a_job_id(client: TestClient, worker: GenesisWorker) -> None:
    _archive(worker)
    r = client.post(
        "/v1/backups/restore",
        json={"archive": "backup-2026-11-23T14-30-00.tar.gz", "confirm": True},
    )
    assert r.status_code == 202
    assert r.json()["job_id"]


# --- POST /v1/backups/restore/upload -----------------------------------------


def test_the_upload_accepts_an_archive(client: TestClient, worker: GenesisWorker) -> None:
    r = client.post(
        "/v1/backups/restore/upload?confirm=true",
        files={"file": ("uploaded.tar.gz", b"not-a-real-archive", "application/gzip")},
    )
    assert r.status_code == 202
    assert r.json()["job_id"]
    assert (worker.backup_path() / "uploaded.tar.gz").is_file()


def test_the_upload_creates_the_archive_directory_0700(
    client: TestClient, worker: GenesisWorker
) -> None:
    """The archives hold secrets — the directory is 0700 (ADR-050 §4)."""
    r = client.post(
        "/v1/backups/restore/upload?confirm=true",
        files={"file": ("uploaded.tar.gz", b"not-a-real-archive", "application/gzip")},
    )
    assert r.status_code == 202
    assert worker.backup_path().stat().st_mode & 0o777 == 0o700
    assert (worker.backup_path() / "uploaded.tar.gz").stat().st_mode & 0o777 == 0o600


def test_the_upload_refuses_without_a_confirmation(client: TestClient) -> None:
    r = client.post(
        "/v1/backups/restore/upload",
        files={"file": ("uploaded.tar.gz", b"payload", "application/gzip")},
    )
    assert r.status_code == 409


def test_the_upload_refuses_an_empty_archive(client: TestClient) -> None:
    r = client.post(
        "/v1/backups/restore/upload?confirm=true",
        files={"file": ("uploaded.tar.gz", b"", "application/gzip")},
    )
    assert r.status_code == 400


# --- GET /v1/backups/jobs/{job_id} -------------------------------------------


def test_the_job_endpoint_reports_the_run(client: TestClient) -> None:
    started = client.post("/v1/backups", json={})
    job_id = started.json()["job_id"]

    r = client.get(f"/v1/backups/jobs/{job_id}")
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == job_id
    assert body["kind"] == "backup"
    assert body["state"] in {"running", "complete", "failed"}
    assert isinstance(body["log"], list)


def test_an_unknown_job_is_404(client: TestClient) -> None:
    r = client.get("/v1/backups/jobs/nope")
    assert r.status_code == 404


def test_a_corrupt_settings_file_is_a_500_with_a_detail(
    client: TestClient, worker: GenesisWorker
) -> None:
    """A broken scope definition must not take the endpoint down opaquely."""
    path = backup_settings_path(worker.settings.paths.config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[1, 2, 3]")

    r = client.get("/v1/backups")
    assert r.status_code == 500
    assert "backup settings" in r.json()["detail"]

    # The archive list does not read the scope definition — it stays up.
    r = client.get("/v1/backups/archives")
    assert r.status_code == 200


# --- GET /v1/backups — the preflight -----------------------------------------


def test_the_status_carries_the_preflight(client: TestClient, worker: GenesisWorker) -> None:
    r = client.get("/v1/backups")
    assert r.status_code == 200
    findings = r.json()["preflight"]
    assert isinstance(findings, list)
    for finding in findings:
        assert set(finding) >= {
            "archive_path",
            "source",
            "exists",
            "owner_uid",
            "owner_name",
            "mode",
            "readable",
            "writable",
            "reason",
            "remediation",
        }


def test_the_preflight_names_a_path_the_worker_cannot_read(
    client: TestClient, worker: GenesisWorker
) -> None:
    """The audit says which path is the problem — and what to run about it."""
    data_dir = worker.settings.paths.data_dir / "cptr"
    data_dir.mkdir(parents=True)
    data_dir.chmod(0o000)
    try:
        r = client.get("/v1/backups")
    finally:
        data_dir.chmod(0o700)

    assert r.status_code == 200
    findings = r.json()["preflight"]
    finding = next(f for f in findings if f["archive_path"] == "data/cptr")
    assert finding["readable"] is False
    assert finding["mode"] == "0000"
    assert "not readable by the worker" in finding["reason"]
    assert finding["remediation"].startswith('sudo chown -R "$(id -u):$(id -g)" ')


# --- the archive's gaps ------------------------------------------------------


def test_the_archive_gaps_come_from_the_index(client: TestClient, worker: GenesisWorker) -> None:
    """The gaps of a stored archive are read from the index, not the archive."""
    from genesis_worker.utils.state.backups import (
        BackupArchiveRecord,
        BackupState,
        write_backup_state,
    )

    name = "backup-2026-11-23T14-30-00.tar.gz"
    _archive(worker, name)
    write_backup_state(
        worker.settings.paths.state_dir,
        BackupState(
            archives=(
                BackupArchiveRecord(
                    name=name,
                    size_bytes=10,
                    created_at="2026-11-23T14:30:00+00:00",
                    skipped_paths=("data/immich/db",),
                ),
            )
        ),
    )

    assert worker.backup_archive_gaps(name) == ["data/immich/db"]


def test_the_gaps_of_a_foreign_archive_come_from_its_manifest(
    client: TestClient, worker: GenesisWorker
) -> None:
    """An archive the worker did not build has no record — its manifest is read."""
    import io
    import json
    import tarfile

    name = "uploaded.tar.gz"
    archive = worker.backup_path()
    archive.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 2,
        "complete": False,
        "skipped": [{"path": "data/paperless/db", "source": "x", "reason": "permission denied"}],
        "scope": [],
        "files": [],
    }
    raw = json.dumps(manifest).encode()
    with tarfile.open(archive / name, "w:gz") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))

    assert worker.backup_archive_gaps(name) == ["data/paperless/db"]


def test_an_uploaded_archive_is_indexed_with_its_gaps(worker: GenesisWorker) -> None:
    """The upload records the gaps — the panel never reads the manifest.

    The manifest is the archive's last member: reading it decompresses
    the whole archive, and the restore panel is re-rendered on every
    interaction. The index carries the gaps instead.
    """
    import io
    import json
    import tarfile

    from genesis_worker.utils.state.backups import read_backup_state

    manifest = {
        "schema_version": 2,
        "complete": False,
        "skipped": [{"path": "data/paperless/db", "source": "x", "reason": "permission denied"}],
        "scope": [],
        "files": [],
    }
    raw = json.dumps(manifest).encode()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))

    name = worker.save_uploaded_archive(buffer.getvalue(), "uploaded.tar.gz")

    # The index knows the archive and its gaps.
    record = next(
        r for r in read_backup_state(worker.settings.paths.state_dir).archives if r.name == name
    )
    assert record.skipped_paths == ("data/paperless/db",)
    assert record.skipped_count == 1
    # And the gaps are answered from the index — the manifest is not read.
    assert worker.backup_archive_gaps(name) == ["data/paperless/db"]


def test_the_gaps_of_an_indexed_archive_never_read_the_manifest(
    worker: GenesisWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common path must not touch the archive at all."""
    from genesis_worker.utils.backups import archive as archive_module
    from genesis_worker.utils.state.backups import (
        BackupArchiveRecord,
        BackupState,
        write_backup_state,
    )

    name = "backup-2026-11-23T14-30-00.tar.gz"
    _archive(worker, name)
    write_backup_state(
        worker.settings.paths.state_dir,
        BackupState(
            archives=(
                BackupArchiveRecord(
                    name=name,
                    size_bytes=10,
                    created_at="2026-11-23T14:30:00+00:00",
                    skipped_paths=("data/immich/db",),
                    skipped_count=1,
                ),
            )
        ),
    )

    def boom(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("the manifest must not be read for an indexed archive")

    monkeypatch.setattr(archive_module, "read_manifest", boom)

    assert worker.backup_archive_gaps(name) == ["data/immich/db"]


def test_an_empty_gap_record_is_authoritative(
    worker: GenesisWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record with no gaps answers "no gaps" — the manifest is not read.

    The other way round, the manifest would be decompressed on every
    render of the restore panel — for every *complete* archive, which
    is the common case. A future change that only answers from a record
    with gaps would bring that back, silently.
    """
    import io
    import json
    import tarfile

    from genesis_worker.utils.backups import archive as archive_module
    from genesis_worker.utils.state.backups import (
        BackupArchiveRecord,
        BackupState,
        write_backup_state,
    )

    name = "backup-2026-11-23T14-30-00.tar.gz"
    archive = worker.backup_path()
    archive.mkdir(parents=True, exist_ok=True)
    # The archive itself does carry gaps — the record says it does not.
    manifest = {
        "schema_version": 2,
        "complete": False,
        "skipped": [{"path": "data/immich/db", "source": "x", "reason": "permission denied"}],
        "scope": [],
        "files": [],
    }
    raw = json.dumps(manifest).encode()
    with tarfile.open(archive / name, "w:gz") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    write_backup_state(
        worker.settings.paths.state_dir,
        BackupState(
            archives=(
                BackupArchiveRecord(
                    name=name,
                    size_bytes=10,
                    created_at="2026-11-23T14:30:00+00:00",
                    skipped_paths=(),
                    skipped_count=0,
                ),
            )
        ),
    )

    def boom(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("the manifest must not be read for an indexed archive")

    monkeypatch.setattr(archive_module, "read_manifest", boom)

    assert worker.backup_archive_gaps(name) == []
