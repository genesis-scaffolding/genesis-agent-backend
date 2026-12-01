"""The backup job: thread, cancel event, capped log, terminal states (ADR-050).

The job's state lives **on disk** (``<state_dir>/backups/jobs/<id>.json``),
not in memory: the worker is two processes (the Streamlit UI and the
FastAPI API) and a run started through one must be visible to the
other. The on-disk state is authoritative; the in-memory copy is a
cache of it.

The thread is a daemon: a worker restart mid-run leaves a job file
behind, and the next reader sees a job whose pid is gone and treats it
as stale rather than waiting for it forever.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..models import BackupJobView, BackupReport

JOB_DIRNAME = "jobs"
# The jobs live under ``<state_dir>/backups/jobs/`` — beside the node's
# other backup state.
JOBS_PARENT = "backups"
LOG_CAP = 200
_FILE_MODE = 0o600


class JobCancelled(Exception):
    """Raised inside a job's work to signal cancellation."""


class BackupInProgressError(RuntimeError):
    """A backup run is already in flight on this node.

    The route layer translates it to ``409 Conflict`` — the second
    request must be told, not queued behind the first.
    """


@dataclass
class JobContext:
    """What a job's work gets to report with."""

    job_id: str
    _log: Callable[[str], None]
    _phase: Callable[[str], None]
    _cancelled: Callable[[], bool]

    def log(self, line: str) -> None:
        self._log(line)

    def phase(self, name: str) -> None:
        self._phase(name)

    def cancelled(self) -> bool:
        return self._cancelled()


JobWork = Callable[[JobContext], BackupReport]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def jobs_dir(state_dir: Path) -> Path:
    return state_dir / JOBS_PARENT / JOB_DIRNAME


def job_path(state_dir: Path, job_id: str) -> Path:
    return jobs_dir(state_dir) / f"{job_id}.json"


def write_job(state_dir: Path, job: BackupJobView) -> None:
    """Persist a job's state atomically, mode ``0600``."""
    path = job_path(state_dir, job.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(job.to_dict(), indent=2, sort_keys=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(payload)
        tmp.chmod(_FILE_MODE)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def read_job(state_dir: Path, job_id: str) -> BackupJobView | None:
    """Read one job's state. A missing or corrupt file reads as ``None``."""
    path = job_path(state_dir, job_id)
    try:
        raw = path.read_text()
    except (FileNotFoundError, OSError):
        return None
    try:
        data: Any = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return BackupJobView.from_dict(data)


def list_jobs(state_dir: Path) -> list[BackupJobView]:
    """Every job the node knows about, newest first."""
    directory = jobs_dir(state_dir)
    if not directory.is_dir():
        return []
    out: list[BackupJobView] = []
    for path in sorted(directory.glob("*.json")):
        job = read_job(state_dir, path.stem)
        if job is not None:
            out.append(job)
    out.sort(key=lambda j: j.created_at, reverse=True)
    return out


def pid_alive(pid: int) -> bool:
    """Whether a pid still names a live process."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def in_flight_jobs(state_dir: Path) -> list[BackupJobView]:
    """The jobs that are still running.

    A job left ``running`` by a crashed process is stale, not in flight:
    its pid is gone.
    """
    return [job for job in list_jobs(state_dir) if job.state == "running" and pid_alive(job.pid)]


class BackupJobManager:
    """Runs backup work in a daemon thread and keeps its state on disk."""

    def __init__(self, state_dir: Path) -> None:
        self._state_dir = state_dir
        self._lock = threading.Lock()
        self._cancel = threading.Event()

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    def get(self, job_id: str) -> BackupJobView | None:
        return read_job(self._state_dir, job_id)

    def list(self) -> list[BackupJobView]:
        return list_jobs(self._state_dir)

    def in_flight(self) -> list[BackupJobView]:
        return in_flight_jobs(self._state_dir)

    def cancel(self, job_id: str) -> bool:
        """Ask the running job to stop. Idempotent."""
        job = self.get(job_id)
        if job is None or job.state != "running":
            return False
        self._cancel.set()
        return True

    def start(self, kind: str, work: JobWork) -> str:
        """Start a job. Returns its id."""
        job_id = uuid.uuid4().hex
        now = _now_iso()
        job = BackupJobView(
            id=job_id,
            kind=kind,
            state="running",
            phase="queued",
            created_at=now,
            updated_at=now,
            pid=os.getpid(),
        )
        write_job(self._state_dir, job)
        self._cancel = threading.Event()
        thread = threading.Thread(
            target=self._run,
            args=(job_id, work, self._cancel),
            name=f"backup-{job_id}",
            daemon=True,
        )
        thread.start()
        return job_id

    # --- the thread -------------------------------------------------------

    def _run(self, job_id: str, work: JobWork, cancel: threading.Event) -> None:
        log_lines: list[str] = []
        phase = "running"

        def log(line: str) -> None:
            with self._lock:
                log_lines.append(line)
                if len(log_lines) > LOG_CAP:
                    del log_lines[: len(log_lines) - LOG_CAP]
                self._update(job_id, phase=phase, log=tuple(log_lines))

        def set_phase(name: str) -> None:
            nonlocal phase
            with self._lock:
                phase = name
                self._update(job_id, phase=name, log=tuple(log_lines))

        context = JobContext(
            job_id=job_id,
            _log=log,
            _phase=set_phase,
            _cancelled=cancel.is_set,
        )
        report: BackupReport | None = None
        state = "complete"
        try:
            report = work(context)
            state = "complete" if report.ok else "failed"
        except JobCancelled:
            state = "cancelled"
        except Exception as exc:  # noqa: BLE001 — a failed job is a state, not a crash
            state = "failed"
            log(f"{type(exc).__name__}: {exc}")
            report = BackupReport(
                kind="failed",
                ok=False,
                started_at=_now_iso(),
                finished_at=_now_iso(),
                message=f"{type(exc).__name__}: {exc}",
            )
        with self._lock:
            self._update(
                job_id,
                state=state,
                phase=state,
                log=tuple(log_lines),
                report=report,
            )

    def _update(
        self,
        job_id: str,
        *,
        state: str | None = None,
        phase: str | None = None,
        log: tuple[str, ...] | None = None,
        report: BackupReport | None = None,
    ) -> None:
        """Rewrite the job's on-disk state."""
        current = read_job(self._state_dir, job_id)
        if current is None:
            return
        updated = BackupJobView(
            id=current.id,
            kind=current.kind,
            state=state or current.state,
            phase=phase if phase is not None else current.phase,
            created_at=current.created_at,
            updated_at=_now_iso(),
            pid=current.pid,
            log=log if log is not None else current.log,
            report=report if report is not None else current.report,
        )
        try:
            write_job(self._state_dir, updated)
        except OSError:
            return


__all__ = [
    "JOB_DIRNAME",
    "LOG_CAP",
    "BackupInProgressError",
    "BackupJobManager",
    "JobCancelled",
    "JobContext",
    "JobWork",
    "in_flight_jobs",
    "job_path",
    "jobs_dir",
    "list_jobs",
    "pid_alive",
    "read_job",
    "write_job",
]
