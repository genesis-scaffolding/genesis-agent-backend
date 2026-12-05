"""The count-based rotation (ADR-050).

Nautical's rule: keep the newest N archives. docker-volume-backup's
pruning-prefix rule: only files this worker named are eligible for
deletion.
"""

from __future__ import annotations

from pathlib import Path

from genesis_worker.utils.backups.rotate import (
    archive_name,
    is_managed_archive,
    rotate_archives,
)


def _archive(backup_dir: Path, stamp: str) -> Path:
    path = backup_dir / archive_name(stamp)
    path.write_bytes(b"payload")
    return path


def test_the_rotation_keeps_the_newest_n(tmp_path: Path) -> None:
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    for day in range(1, 6):
        _archive(backup_dir, f"2026-11-{day:02d}T10-00-00")

    deleted = rotate_archives(backup_dir, 2)

    remaining = sorted(p.name for p in backup_dir.iterdir())
    assert remaining == [
        "backup-2026-11-04T10-00-00.tar.gz",
        "backup-2026-11-05T10-00-00.tar.gz",
    ]
    assert len(deleted) == 3


def test_a_foreign_file_in_the_directory_survives(tmp_path: Path) -> None:
    """The pruning-prefix rule — only our own names are eligible."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    _archive(backup_dir, "2026-11-01T10-00-00")
    _archive(backup_dir, "2026-11-02T10-00-00")
    foreign = backup_dir / "hand-placed.tar.gz"
    foreign.write_bytes(b"mine")
    notes = backup_dir / "README.txt"
    notes.write_text("notes")

    rotate_archives(backup_dir, 1)

    assert foreign.is_file()
    assert notes.is_file()
    assert not (backup_dir / "backup-2026-11-01T10-00-00.tar.gz").exists()


def test_a_rotation_with_keep_one(tmp_path: Path) -> None:
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    for day in range(1, 4):
        _archive(backup_dir, f"2026-11-{day:02d}T10-00-00")

    rotate_archives(backup_dir, 1)

    remaining = [p.name for p in backup_dir.iterdir()]
    assert remaining == ["backup-2026-11-03T10-00-00.tar.gz"]


def test_an_empty_directory_rotates_to_nothing(tmp_path: Path) -> None:
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    assert rotate_archives(backup_dir, 7) == []


def test_the_managed_name_pattern(tmp_path: Path) -> None:
    assert is_managed_archive("backup-2026-11-23T14-30-00.tar.gz")
    assert not is_managed_archive("backup-manual.tar.gz")
    assert not is_managed_archive("notes.txt")
    assert not is_managed_archive("backup-2026-11-23.tar.gz")
