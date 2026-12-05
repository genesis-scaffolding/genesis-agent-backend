"""Persistence for the node's backup index (ADR-050).

Stored at ``<state_dir>/backups.yaml``:

```yaml
archives:
  - name: backup-2026-11-23T14-30-00.tar.gz
    size_bytes: 12345
    created_at: "2026-11-23T14:30:00"
    sha256: "..."
    verified: true
last_report:
  kind: backup
  ok: true
```

The file mirrors ``port_allocations.yaml``'s discipline: atomic write
(sibling ``.tmp`` + ``os.replace``), mode ``0600``, mutated under an
exclusive ``flock`` on the **sibling** lock file with a re-read inside
the lock. The lock is a sibling because the registry is written by
atomic rename, which swaps the inode — a lock held on the old inode
would not exclude the next writer. The worker is two processes (the
Streamlit UI and the FastAPI API) and either can start a run.

The archives themselves live in ``<backup_path>``, not here: this file
is the index that points at them.
"""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

_STATE_FILE = "backups.yaml"
_LOCK_FILE = "backups.lock"
_FILE_MODE = 0o600


class BackupBusyError(RuntimeError):
    """Another backup run holds the node's backup lock."""


@dataclass(frozen=True)
class BackupArchiveRecord:
    """One archive in the index."""

    name: str
    size_bytes: int
    created_at: str
    sha256: str | None = None
    verified: bool = False
    # The paths the archive could not capture. The manifest carries the
    # full list, but the manifest is the archive's last member — reading
    # it means decompressing the whole archive, which no page render
    # should pay for. The list is the first 50; ``skipped_count`` is the
    # total.
    skipped_paths: tuple[str, ...] = ()
    skipped_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "size_bytes": self.size_bytes,
            "created_at": self.created_at,
            "sha256": self.sha256,
            "verified": self.verified,
            "skipped_paths": list(self.skipped_paths),
            "skipped_count": self.skipped_count,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BackupArchiveRecord:
        skipped = tuple(str(s) for s in raw.get("skipped_paths", []) or [])
        return cls(
            name=str(raw.get("name", "")),
            size_bytes=int(raw.get("size_bytes", 0) or 0),
            created_at=str(raw.get("created_at", "")),
            sha256=raw.get("sha256"),
            verified=bool(raw.get("verified", False)),
            skipped_paths=skipped,
            skipped_count=int(raw.get("skipped_count", len(skipped)) or 0),
        )


@dataclass(frozen=True)
class BackupState:
    """The whole index: the archives and the last run's report."""

    archives: tuple[BackupArchiveRecord, ...] = ()
    last_report: dict[str, Any] | None = None


def backups_state_path(state_dir: Path) -> Path:
    return state_dir / _STATE_FILE


def backups_lock_path(state_dir: Path) -> Path:
    return state_dir / _LOCK_FILE


def read_backup_state(state_dir: Path) -> BackupState:
    """Read the index. A missing or corrupt file reads as empty."""
    try:
        text = backups_state_path(state_dir).read_text()
    except (FileNotFoundError, OSError):
        return BackupState()
    try:
        data: Any = yaml.safe_load(text)
    except yaml.YAMLError:
        return BackupState()
    if not isinstance(data, dict):
        return BackupState()
    raw_archives = data.get("archives")
    archives: list[BackupArchiveRecord] = []
    if isinstance(raw_archives, list):
        for entry in raw_archives:
            if not isinstance(entry, dict):
                continue
            archives.append(BackupArchiveRecord.from_dict(entry))
    raw_report = data.get("last_report")
    report = raw_report if isinstance(raw_report, dict) else None
    return BackupState(archives=tuple(archives), last_report=report)


def write_backup_state(state_dir: Path, state: BackupState) -> None:
    """Write the index atomically, mode ``0600``."""
    payload = yaml.safe_dump(
        {
            "archives": [a.to_dict() for a in state.archives],
            "last_report": state.last_report or {},
        },
        sort_keys=True,
    )
    state_dir.mkdir(parents=True, exist_ok=True)
    path = backups_state_path(state_dir)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(payload)
        tmp.chmod(_FILE_MODE)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def update_backup_state(state_dir: Path, mutate: Callable[[BackupState], BackupState]) -> None:
    """Mutate the index under the node's backup lock, re-reading inside it.

    The re-read matters: the other worker process's writes are only
    visible after a fresh read, so locking alone is not enough.
    """
    with node_backup_lock(state_dir):
        write_backup_state(state_dir, mutate(read_backup_state(state_dir)))


@contextmanager
def node_backup_lock(state_dir: Path, *, timeout_s: float = 0.0) -> Iterator[None]:
    """Hold the node's backup lock for the duration of the block.

    Raises :class:`BackupBusyError` when the lock cannot be taken within
    ``timeout_s`` — the second of two racing runs must be told, not
    left to block forever.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(backups_lock_path(state_dir), os.O_RDWR | os.O_CREAT, _FILE_MODE)
    deadline = time.monotonic() + max(timeout_s, 0.0)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise BackupBusyError(
                        "another backup run holds the node's backup lock"
                    ) from exc
                time.sleep(0.1)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


__all__ = [
    "BackupArchiveRecord",
    "BackupBusyError",
    "BackupState",
    "backups_lock_path",
    "backups_state_path",
    "node_backup_lock",
    "read_backup_state",
    "update_backup_state",
    "write_backup_state",
]
