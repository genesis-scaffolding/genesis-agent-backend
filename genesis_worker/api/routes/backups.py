"""The node backup endpoints (ADR-050).

A backup run stops every service, builds the archive and restarts them
— it takes minutes, so every write endpoint is job-based: the caller
gets a ``job_id`` and polls ``GET /v1/backups/jobs/{job_id}``.

These are the worker's first write endpoints outside service control
(ADR-038). They inherit the same posture: no application-level auth,
the network (Tailscale) is the gate, and the contract is frozen in
``docs/notes/node-backup-contract.md`` so a future orchestrator can
drive a cluster-wide backup without a second design.

Errors:
    404 — unknown archive, or unknown job.
    409 — a run is already in flight, or a restore without ``confirm``.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

from ... import GenesisWorker
from ...utils.backups.job import BackupInProgressError
from ..deps import WorkerDep
from ..schemas import (
    BackupArchiveSchema,
    BackupJobAcceptedSchema,
    BackupJobSchema,
    BackupRestoreRequest,
    BackupStartRequest,
    BackupStatusSchema,
)

router = APIRouter()


def _archives(worker: GenesisWorker) -> list[BackupArchiveSchema]:
    return [
        BackupArchiveSchema(
            name=archive.name,
            size_bytes=archive.size_bytes,
            created_at=archive.created_at,
            sha256=archive.sha256,
            verified=archive.verified,
        )
        for archive in worker.backup_archives()
    ]


@router.get("/backups", response_model=BackupStatusSchema)
def backup_status(worker: WorkerDep) -> BackupStatusSchema:
    """The settings, the archives, the last report, the in-flight job and the preflight.

    Errors:
        500 — the node's backup settings file is malformed.
    """
    try:
        status = worker.backup_status()
    except (OSError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"the node's backup settings could not be read: {exc}",
        ) from exc
    job = status.get("job")
    preflight = status.get("preflight")
    return BackupStatusSchema(
        settings=status["settings"],
        archives=_archives(worker),
        last_report=status.get("last_report"),
        job=BackupJobSchema.from_view(job) if isinstance(job, dict) else None,
        preflight=preflight if isinstance(preflight, list) else [],
    )


@router.get("/backups/archives", response_model=list[BackupArchiveSchema])
def list_archives(worker: WorkerDep) -> list[BackupArchiveSchema]:
    """The stored archives, newest first.

    Errors:
        500 — the node's backup settings file is malformed.
    """
    try:
        return _archives(worker)
    except (OSError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=500,
            detail=f"the node's backup settings could not be read: {exc}",
        ) from exc


@router.get("/backups/archives/{name}/download")
def download_archive(name: str, worker: WorkerDep) -> FileResponse:
    """Serve an archive's bytes.

    Errors:
        404 — no archive with that name.
    """
    try:
        path = worker.backup_archive_path(name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path, media_type="application/gzip", filename=path.name)


@router.post("/backups", response_model=BackupJobAcceptedSchema, status_code=202)
def start_backup(
    worker: WorkerDep,
    body: BackupStartRequest | None = None,
) -> BackupJobAcceptedSchema:
    """Start a backup run.

    Errors:
        409 — a run is already in flight on this node.
    """
    include_vaults = body.include_vaults if body is not None else None
    try:
        job_id = worker.start_backup(include_vaults=include_vaults)
    except BackupInProgressError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return BackupJobAcceptedSchema(job_id=job_id)


@router.post("/backups/restore", response_model=BackupJobAcceptedSchema, status_code=202)
def start_restore(
    worker: WorkerDep,
    body: BackupRestoreRequest,
) -> BackupJobAcceptedSchema:
    """Restore a stored archive.

    Errors:
        404 — no archive with that name.
        409 — the confirmation is missing, or a run is already in flight.
    """
    if not body.confirm:
        raise HTTPException(status_code=409, detail="a restore needs an explicit confirmation")
    try:
        job_id = worker.start_restore(
            body.archive,
            confirm=True,
            allow_host_mismatch=body.allow_host_mismatch,
        )
    except BackupInProgressError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return BackupJobAcceptedSchema(job_id=job_id)


@router.post("/backups/restore/upload", response_model=BackupJobAcceptedSchema, status_code=202)
async def start_restore_upload(
    worker: WorkerDep,
    file: Annotated[UploadFile, File()],
    confirm: bool = False,
) -> BackupJobAcceptedSchema:
    """Restore an uploaded archive.

    The upload is written into the backup directory and restored from
    there, so the restore path is the same one the stored archives take.

    Errors:
        400 — the upload is empty.
        404 — the upload could not be stored.
        409 — the confirmation is missing, or a run is already in flight.
    """
    if not confirm:
        raise HTTPException(status_code=409, detail="a restore needs an explicit confirmation")
    payload = await file.read()
    if not payload:
        raise HTTPException(status_code=400, detail="the uploaded archive is empty")
    try:
        name = worker.save_uploaded_archive(payload, file.filename or "uploaded.tar.gz")
        job_id = worker.start_restore(name, confirm=True)
    except BackupInProgressError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return BackupJobAcceptedSchema(job_id=job_id)


@router.get("/backups/jobs/{job_id}", response_model=BackupJobSchema)
def get_backup_job(job_id: str, worker: WorkerDep) -> BackupJobSchema:
    """One job's state, progress log and report.

    Errors:
        404 — no job with that id.
    """
    job = worker.backup_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"unknown backup job: {job_id}")
    return BackupJobSchema.from_view(job)


__all__ = ["router"]
