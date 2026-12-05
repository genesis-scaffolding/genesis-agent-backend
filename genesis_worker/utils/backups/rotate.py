"""Count-based rotation with the pruning-prefix rule (ADR-050).

Nautical's rule, adopted: keep the newest ``keep`` archives. The
pruning-prefix rule is docker-volume-backup's: only files this worker
named are eligible for deletion, so a hand-placed archive (or a
half-written file from another tool) in the same directory survives.

The archives are named after their run, so the name sorts by age:

    backup-2026-11-23T14-30-00.tar.gz
"""

from __future__ import annotations

import re
from pathlib import Path

# The managed-archive name pattern. A file that does not match is not
# ours and is never deleted.
ARCHIVE_NAME_RE = re.compile(r"^backup-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}\.tar\.gz$")


def archive_name(timestamp: str) -> str:
    """The archive file name for a run's timestamp (``YYYY-MM-DDTHH-MM-SS``)."""
    return f"backup-{timestamp}.tar.gz"


def is_managed_archive(name: str) -> bool:
    """Whether ``name`` is one of our archives."""
    return bool(ARCHIVE_NAME_RE.match(name))


def rotate_archives(backup_dir: Path, keep: int) -> list[Path]:
    """Delete every managed archive beyond the newest ``keep``.

    Returns the paths that were deleted. Files that do not match the
    managed pattern are left alone.
    """
    keep = max(keep, 1)
    try:
        candidates = [p for p in backup_dir.iterdir() if p.is_file() and is_managed_archive(p.name)]
    except OSError:
        return []
    candidates.sort(key=lambda p: p.name, reverse=True)
    deleted: list[Path] = []
    for path in candidates[keep:]:
        try:
            path.unlink()
        except OSError:
            continue
        deleted.append(path)
    return deleted


__all__ = ["ARCHIVE_NAME_RE", "archive_name", "is_managed_archive", "rotate_archives"]
