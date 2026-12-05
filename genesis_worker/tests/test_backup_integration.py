"""The backup/restore round trip against a real container (ADR-050).

Opt-in: ``pytest -m integration``. It runs a real container with a
bind-mounted SQLite database, stops it for real while the archive is
built, mutates the database and restores the archive — the hermetic
round trip's counterpart with docker in the loop.

The container is ``alpine:3`` running ``sleep``: the point of the test
is that the data directory is bind-mounted and that the service is
genuinely stopped and restarted, not that the image can do SQLite.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import uuid
from pathlib import Path

import pytest

from genesis_worker.contracts import StartResult, StopResult
from genesis_worker.utils.backups.runner import (
    BackupRunRequest,
    RestoreRunRequest,
    run_backup,
    run_restore,
)
from genesis_worker.utils.backups.scope import ScopeEntry

pytestmark = pytest.mark.integration

_IMAGE = "alpine:3"


def _docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )


class ContainerService:
    """A service handle that drives a real container."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.events: list[str] = []

    def is_running(self) -> bool:
        result = _docker("inspect", "-f", "{{.State.Running}}", self.name)
        return result.stdout.strip() == "true"

    def stop(self) -> StopResult:
        self.events.append("stop")
        result = _docker("stop", self.name)
        if result.returncode != 0:
            return StopResult(ok=False, message=result.stderr.strip())
        return StopResult(ok=True, message="stopped")

    def start(self) -> StartResult:
        self.events.append("start")
        result = _docker("start", self.name)
        if result.returncode != 0:
            return StartResult(ok=False, message=result.stderr.strip())
        return StartResult(ok=True, message="started")

    def wait_ready(self, timeout_s: float) -> bool:
        self.events.append("ready")
        return self.is_running()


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


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
def test_a_real_container_round_trip(tmp_path: Path) -> None:
    container = f"backup-it-{uuid.uuid4().hex[:8]}"
    data = tmp_path / "data" / "demo"
    data.mkdir(parents=True)
    db = data / "vault.db"
    _seed(db, ["one"])

    run = _docker(
        "run",
        "-d",
        "--name",
        container,
        "-v",
        f"{data}:/data",
        _IMAGE,
        "sleep",
        "300",
    )
    if run.returncode != 0:
        pytest.skip(f"could not start the container: {run.stderr.strip()}")
    try:
        svc = ContainerService(container)
        assert svc.is_running()

        entry = ScopeEntry(kind="data", label="demo", source=data, archive_path="data/demo")
        report = run_backup(
            BackupRunRequest(
                backup_dir=tmp_path / "backups",
                state_dir=tmp_path / "state",
                entries=[entry],
                services=[svc],
                keep=7,
                restart_batch=2,
                stop_timeout_s=30,
                hostname="integration-host",
                worker_version="0.1.0",
            )
        )
        assert report.ok, report.failures
        assert svc.events == ["stop", "start", "ready"]
        assert svc.is_running()

        archive = tmp_path / "backups" / str(report.archive_name)
        assert archive.is_file()

        _seed(db, ["two"])
        assert _rows(db) == ["one", "two"]

        restore = run_restore(
            RestoreRunRequest(
                backup_dir=tmp_path / "backups",
                state_dir=tmp_path / "state",
                archive=archive,
                services=[svc],
                restart_batch=2,
                stop_timeout_s=30,
                allowed_roots=(tmp_path / "data",),
                hostname="integration-host",
            )
        )
        assert restore.ok, restore.failures
        assert _rows(db) == ["one"]
        assert svc.is_running()
    finally:
        _docker("rm", "-f", container)
