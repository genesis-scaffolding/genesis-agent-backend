"""The ownership audit — what the worker can and cannot read (ADR-050 §9).

A service's data directory is not necessarily the worker's: the Docker
daemon creates a missing bind-mount source as **root**, and a container
that runs as root writes files the host user cannot read. The backup
cannot archive what it cannot read, so the operator has to know which
paths those are — before the run, not from a failed archive.

The audit is cheap: one ``stat`` per scope entry, one ``scandir`` per
entry, one ``stat`` per immediate subdirectory. It never walks a tree.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .archive import path_glob_excluded
from .scope import ScopeEntry


@dataclass(frozen=True)
class ScopeAudit:
    """One path's ownership and what the worker can do with it."""

    # The path as the archive names it (``data/immich``).
    archive_path: str
    source: Path
    exists: bool
    owner_uid: int | None
    owner_name: str
    mode: str
    # Can the worker read the path (list a directory, open a file)?
    readable: bool
    # Can the worker write in it — and replace it during a restore?
    writable: bool
    reason: str
    remediation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive_path": self.archive_path,
            "source": str(self.source),
            "exists": self.exists,
            "owner_uid": self.owner_uid,
            "owner_name": self.owner_name,
            "mode": self.mode,
            "readable": self.readable,
            "writable": self.writable,
            "reason": self.reason,
            "remediation": self.remediation,
        }


def _owner_name(uid: int) -> str:
    """The account name of a uid, or the number itself."""
    try:
        import pwd

        return pwd.getpwuid(uid).pw_name
    except (KeyError, ImportError, OSError):
        return str(uid)


def _perm_bits(mode: int, owner_uid: int, owner_gid: int, uid: int, gid: int) -> tuple[bool, ...]:
    """The ``(read, write, execute)`` bits that apply to ``uid``.

    The owner bits are the high ones, the group bits the middle ones
    and the "other" bits the low ones — so the shift selects the class.
    """
    if uid == owner_uid:
        shift = 0
    elif gid == owner_gid or gid in os.getgroups():
        shift = 3
    else:
        shift = 6
    return (
        bool(mode & (0o400 >> shift)),
        bool(mode & (0o200 >> shift)),
        bool(mode & (0o100 >> shift)),
    )


def _access(path: Path, info: os.stat_result, uid: int, gid: int) -> tuple[bool, bool]:
    """Whether the worker can read the path and write in it."""
    if uid == 0:
        # Root bypasses the permission bits — the audit must not claim
        # a path is unreadable when the worker can read it.
        return True, True
    read, write, execute = _perm_bits(
        stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid, uid, gid
    )
    if stat.S_ISDIR(info.st_mode):
        return (read and execute), (write and execute)
    return read, write


def _audit_path(
    archive_path: str,
    path: Path,
    *,
    uid: int,
    gid: int,
    check_parent: bool = False,
) -> ScopeAudit:
    """The audit of one path."""
    try:
        info = path.lstat()
    except OSError:
        return ScopeAudit(
            archive_path=archive_path,
            source=path,
            exists=False,
            owner_uid=None,
            owner_name="",
            mode="",
            readable=True,
            writable=True,
            reason="does not exist",
            remediation="",
        )
    mode = stat.S_IMODE(info.st_mode)
    mode_text = f"{mode:04o}"
    readable, writable = _access(path, info, uid, gid)
    owner_name = _owner_name(info.st_uid)

    problems: list[str] = []
    if not readable:
        problems.append("not readable by the worker")
    if not writable:
        problems.append("the worker cannot write in it")
    if check_parent:
        parent = path.parent
        try:
            parent_info = parent.lstat()
        except OSError:
            parent_info = None
        if parent_info is not None and not _access(parent, parent_info, uid, gid)[1]:
            problems.append("the worker cannot replace it — the parent directory is not writable")

    reason = ""
    if problems:
        reason = f"owned by {owner_name} ({mode_text}) — " + "; ".join(problems)
    remediation = ""
    if problems:
        remediation = f'sudo chown -R "$(id -u):$(id -g)" {path}'
    return ScopeAudit(
        archive_path=archive_path,
        source=path,
        exists=True,
        owner_uid=info.st_uid,
        owner_name=owner_name,
        mode=mode_text,
        readable=readable,
        writable=writable,
        reason=reason,
        remediation=remediation,
    )


def audit_scope(
    entries: Sequence[ScopeEntry],
    *,
    exclude_globs: Sequence[str] = (),
    uid: int | None = None,
    gid: int | None = None,
) -> list[ScopeAudit]:
    """Audit the scope: the entries and their immediate subdirectories.

    The top level only — an unreadable *sub*directory is the case that
    bites (a postgres cluster at ``0700``), and a full walk would cost
    the Settings page a scan of the node's data on every render.

    A path the exclude patterns leave out is not audited: it is not in
    the archive, so its ownership is nobody's problem.
    """
    effective_uid = os.getuid() if uid is None else uid
    effective_gid = os.getgid() if gid is None else gid
    out: list[ScopeAudit] = []
    for entry in entries:
        out.append(
            _audit_path(
                entry.archive_path,
                entry.source,
                uid=effective_uid,
                gid=effective_gid,
                check_parent=True,
            )
        )
        if not entry.source.is_dir() or entry.source.is_symlink():
            continue
        try:
            with os.scandir(entry.source) as scan:
                children = sorted(scan, key=lambda child: child.name)
        except OSError:
            continue  # the entry itself already carries the finding
        for child in children:
            archive_path = f"{entry.archive_path}/{child.name}"
            if path_glob_excluded(archive_path, exclude_globs):
                continue
            if not child.is_dir(follow_symlinks=False):
                # A file the worker cannot read is reported by the
                # archive build itself; the audit stays about the
                # directories that hold a service's data.
                continue
            out.append(
                _audit_path(
                    archive_path,
                    Path(child.path),
                    uid=effective_uid,
                    gid=effective_gid,
                )
            )
    return out


__all__ = ["ScopeAudit", "audit_scope"]
