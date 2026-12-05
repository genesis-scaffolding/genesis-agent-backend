"""The backup job: thread, cancel event, capped log, terminal states (ADR-050).

The job's state lives on disk — a run started in one worker process is
visible in the other.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from genesis_worker.utils.backups.job import (
    LOG_CAP,
    BackupJobManager,
    in_flight_jobs,
    list_jobs,
    read_job,
    write_job,
)
from genesis_worker.utils.models import BackupJobView, BackupReport


def _report(ok: bool = True) -> BackupReport:
    return BackupReport(
        kind="backup",
        ok=ok,
        started_at="2026-11-23T14:30:00+00:00",
        finished_at="2026-11-23T14:31:00+00:00",
        message="done",
    )


def _wait_for(predicate, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_a_job_runs_in_a_thread_and_reaches_a_terminal_state(tmp_path: Path) -> None:
    manager = BackupJobManager(tmp_path / "state")

    def work(context):  # type: ignore[no-untyped-def]
        context.log("stopping services")
        context.phase("stopping services")
        return _report()

    job_id = manager.start("backup", work)
    assert _wait_for(lambda: (manager.get(job_id) or _empty()).state == "complete")

    job = manager.get(job_id)
    assert job is not None
    assert job.state == "complete"
    assert job.kind == "backup"
    assert job.report is not None
    assert job.report.ok


def _empty() -> BackupJobView:
    return BackupJobView(id="", kind="", state="", phase="", created_at="", updated_at="")


def test_the_job_state_is_on_disk(tmp_path: Path) -> None:
    """A run started in one process must be visible in the other."""
    state_dir = tmp_path / "state"
    manager = BackupJobManager(state_dir)

    def work(context):  # type: ignore[no-untyped-def]
        return _report()

    job_id = manager.start("backup", work)
    assert _wait_for(lambda: (manager.get(job_id) or _empty()).state == "complete")

    path = state_dir / "backups" / "jobs" / f"{job_id}.json"
    assert path.is_file()
    payload = json.loads(path.read_text())
    assert payload["id"] == job_id
    assert payload["state"] == "complete"


def test_a_failing_job_reaches_the_failed_state(tmp_path: Path) -> None:
    manager = BackupJobManager(tmp_path / "state")

    def work(context):  # type: ignore[no-untyped-def]
        raise RuntimeError("the archive could not be built")

    job_id = manager.start("backup", work)
    assert _wait_for(lambda: (manager.get(job_id) or _empty()).state == "failed")

    job = manager.get(job_id)
    assert job is not None
    assert job.report is not None
    assert not job.report.ok
    assert "the archive could not be built" in job.report.message


def test_the_log_is_capped(tmp_path: Path) -> None:
    manager = BackupJobManager(tmp_path / "state")

    def work(context):  # type: ignore[no-untyped-def]
        for i in range(LOG_CAP + 50):
            context.log(f"line {i}")
        return _report()

    job_id = manager.start("backup", work)
    assert _wait_for(lambda: (manager.get(job_id) or _empty()).state == "complete")

    job = manager.get(job_id)
    assert job is not None
    assert len(job.log) == LOG_CAP
    assert job.log[-1] == f"line {LOG_CAP + 49}"


def test_a_running_job_is_in_flight(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    manager = BackupJobManager(state_dir)
    release = threading.Event()

    def work(context):  # type: ignore[no-untyped-def]
        release.wait(timeout=5.0)
        return _report()

    job_id = manager.start("backup", work)
    assert _wait_for(lambda: bool(in_flight_jobs(state_dir)))
    assert [j.id for j in in_flight_jobs(state_dir)] == [job_id]

    release.set()
    assert _wait_for(lambda: not in_flight_jobs(state_dir))


def test_a_stale_job_from_a_dead_process_is_not_in_flight(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    write_job(
        state_dir,
        BackupJobView(
            id="stale",
            kind="backup",
            state="running",
            phase="building",
            created_at="2026-11-23T14:30:00+00:00",
            updated_at="2026-11-23T14:30:00+00:00",
            pid=2**22 - 1,
        ),
    )
    assert in_flight_jobs(state_dir) == []
    assert [j.id for j in list_jobs(state_dir)] == ["stale"]


def test_the_cancel_event_is_observed(tmp_path: Path) -> None:
    manager = BackupJobManager(tmp_path / "state")
    seen: list[bool] = []

    def work(context):  # type: ignore[no-untyped-def]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if context.cancelled():
                seen.append(True)
                break
            time.sleep(0.01)
        else:
            seen.append(False)
        return _report()

    job_id = manager.start("backup", work)
    assert _wait_for(lambda: manager.get(job_id) is not None)
    assert manager.cancel(job_id)
    assert _wait_for(lambda: (manager.get(job_id) or _empty()).state == "complete")
    assert seen == [True]


def test_an_unknown_job_reads_as_none(tmp_path: Path) -> None:
    manager = BackupJobManager(tmp_path / "state")
    assert manager.get("nope") is None
    assert read_job(tmp_path / "state", "nope") is None
