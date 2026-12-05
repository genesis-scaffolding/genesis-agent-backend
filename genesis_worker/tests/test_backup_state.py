"""The node's backup index (``backups.yaml``) — ADR-050.

Atomic write, mode 0600, an exclusive flock on the sibling lock file
with a re-read inside the lock — the ``port_allocations.yaml``
discipline.
"""

from __future__ import annotations

import os
from pathlib import Path

from genesis_worker.utils.state.backups import (
    BackupArchiveRecord,
    BackupBusyError,
    BackupState,
    backups_lock_path,
    backups_state_path,
    node_backup_lock,
    read_backup_state,
    update_backup_state,
    write_backup_state,
)


def test_the_index_is_written_atomically_with_mode_0600(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    write_backup_state(
        state_dir,
        BackupState(
            archives=(
                BackupArchiveRecord(
                    name="backup-2026-11-23T14-30-00.tar.gz",
                    size_bytes=10,
                    created_at="2026-11-23T14:30:00+00:00",
                ),
            ),
            last_report={"kind": "backup", "ok": True},
        ),
    )
    path = backups_state_path(state_dir)
    assert path.is_file()
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(state_dir.glob("*.tmp"))


def test_the_index_round_trips(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    record = BackupArchiveRecord(
        name="backup-2026-11-23T14-30-00.tar.gz",
        size_bytes=1234,
        created_at="2026-11-23T14:30:00+00:00",
        sha256="abc",
        verified=True,
    )
    write_backup_state(state_dir, BackupState(archives=(record,), last_report={"ok": True}))

    state = read_backup_state(state_dir)
    assert state.archives == (record,)
    assert state.last_report == {"ok": True}


def test_a_missing_index_reads_as_empty(tmp_path: Path) -> None:
    state = read_backup_state(tmp_path / "state")
    assert state.archives == ()
    assert state.last_report is None


def test_a_corrupt_index_reads_as_empty(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    backups_state_path(state_dir).write_text("archives: [unclosed")
    state = read_backup_state(state_dir)
    assert state.archives == ()
    assert state.last_report is None


def test_the_lock_excludes_a_second_holder(tmp_path: Path) -> None:
    """The worker is two processes; the flock is what excludes the second."""
    state_dir = tmp_path / "state"
    with node_backup_lock(state_dir):
        # A second attempt from this process cannot take the lock: the
        # first holder owns it.
        try:
            with node_backup_lock(state_dir, timeout_s=0.0):
                pass
        except BackupBusyError:
            pass
        else:  # pragma: no cover — the lock must exclude
            raise AssertionError("the backup lock must exclude a second holder")


def test_the_lock_is_released_after_the_block(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with node_backup_lock(state_dir):
        pass
    with node_backup_lock(state_dir, timeout_s=0.0):
        pass


def test_the_lock_lives_on_a_sibling_file(tmp_path: Path) -> None:
    """The registry is renamed on every write — the lock cannot live on it."""
    state_dir = tmp_path / "state"
    with node_backup_lock(state_dir):
        pass
    assert backups_lock_path(state_dir).is_file()
    assert backups_lock_path(state_dir) != backups_state_path(state_dir)


def test_the_update_re_reads_inside_the_lock(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    write_backup_state(state_dir, BackupState(archives=(), last_report={"ok": True}))

    def add(state: BackupState) -> BackupState:
        record = BackupArchiveRecord(
            name="backup-2026-11-23T14-30-00.tar.gz",
            size_bytes=1,
            created_at="2026-11-23T14:30:00+00:00",
        )
        return BackupState(
            archives=(*state.archives, record),
            last_report=state.last_report,
        )

    update_backup_state(state_dir, add)
    state = read_backup_state(state_dir)
    assert len(state.archives) == 1
    assert state.last_report == {"ok": True}


def test_the_index_file_is_not_world_readable(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    write_backup_state(state_dir, BackupState())
    mode = backups_state_path(state_dir).stat().st_mode
    assert not mode & 0o077, oct(mode)
    assert os.getpid() > 0


def test_the_record_carries_the_archive_gaps(tmp_path: Path) -> None:
    """The gaps of an archive are in the index.

    The manifest is the archive's last member — reading it means
    decompressing the whole archive, which no page render should pay
    for. The index carries the gaps instead.
    """
    state_dir = tmp_path / "state"
    record = BackupArchiveRecord(
        name="backup-2026-11-23T14-30-00.tar.gz",
        size_bytes=10,
        created_at="2026-11-23T14:30:00+00:00",
        skipped_paths=("data/immich/db",),
    )
    write_backup_state(state_dir, BackupState(archives=(record,)))

    stored = read_backup_state(state_dir).archives[0]
    assert stored.skipped_paths == ("data/immich/db",)
