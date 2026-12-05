"""The ownership preflight — what the worker can and cannot read (ADR-050 §9).

The audit is what turns "the backup failed with EACCES" into "these
three paths are owned by root, here is the command that fixes them".
"""

from __future__ import annotations

import os
from pathlib import Path

from genesis_worker.utils.backups.preflight import audit_scope
from genesis_worker.utils.backups.scope import ScopeEntry

# A uid that is nobody here — the postgres images run as 999.
_OTHER_UID = 999


def _entry(source: Path, archive_path: str = "data/immich") -> ScopeEntry:
    return ScopeEntry(kind="data", label="immich", source=source, archive_path=archive_path)


def test_a_readable_entry_audits_clean(tmp_path: Path) -> None:
    data = tmp_path / "data" / "immich"
    (data / "db").mkdir(parents=True)
    (data / "db" / "PG_VERSION").write_bytes(b"16")

    audits = audit_scope([_entry(data)])

    entry = next(a for a in audits if a.archive_path == "data/immich")
    assert entry.exists
    assert entry.readable
    assert entry.writable
    assert entry.reason == ""
    assert entry.remediation == ""
    child = next(a for a in audits if a.archive_path == "data/immich/db")
    assert child.readable
    assert child.reason == ""


def test_the_audit_names_the_owner_the_mode_and_the_fix(tmp_path: Path) -> None:
    """A path the worker cannot read is named, with the command that fixes it."""
    data = tmp_path / "data" / "immich"
    cluster = data / "db"
    cluster.mkdir(parents=True)
    cluster.chmod(0o700)

    # The reader is somebody else — the worker's own uid cannot read a
    # 0700 directory that is not its own.
    audits = audit_scope([_entry(data)], uid=_OTHER_UID, gid=_OTHER_UID)

    finding = next(a for a in audits if a.archive_path == "data/immich/db")
    assert finding.exists
    assert finding.readable is False
    assert finding.mode == "0700"
    assert finding.owner_uid == os.stat(cluster).st_uid
    assert finding.owner_name
    assert "not readable by the worker" in finding.reason
    assert finding.remediation.startswith('sudo chown -R "$(id -u):$(id -g)" ')
    assert str(cluster) in finding.remediation


def test_a_path_the_worker_cannot_write_in_is_named(tmp_path: Path) -> None:
    """A directory the worker cannot write in cannot be replaced by a restore."""
    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    data.chmod(0o755)

    audits = audit_scope([_entry(data)], uid=_OTHER_UID, gid=_OTHER_UID)

    entry = next(a for a in audits if a.archive_path == "data/immich")
    assert entry.readable is True
    assert entry.writable is False
    assert "cannot write in it" in entry.reason
    assert entry.remediation


def test_a_missing_path_is_not_a_finding(tmp_path: Path) -> None:
    """A service that was never installed has no data dir — that is not a problem."""
    data = tmp_path / "data" / "immich"

    audits = audit_scope([_entry(data)])

    entry = next(a for a in audits if a.archive_path == "data/immich")
    assert entry.exists is False
    assert entry.reason == "does not exist"
    assert entry.remediation == ""


def test_an_excluded_path_is_not_audited(tmp_path: Path) -> None:
    """The model cache is left out of the archive — its ownership is nobody's problem."""
    data = tmp_path / "data" / "immich"
    (data / "ml-cache").mkdir(parents=True)
    (data / "ml-cache").chmod(0o700)

    audits = audit_scope([_entry(data)], exclude_globs=("**/ml-cache/**",), uid=_OTHER_UID)

    assert [a.archive_path for a in audits] == ["data/immich"]


def test_the_audit_covers_the_immediate_subdirectories(tmp_path: Path) -> None:
    """The unreadable directory is the one that bites — a postgres cluster."""
    data = tmp_path / "data" / "immich"
    (data / "db" / "global").mkdir(parents=True)
    (data / "db" / "global" / "pg_control").write_bytes(b"x")
    (data / "upload").mkdir()

    audits = audit_scope([_entry(data)])

    paths = {a.archive_path for a in audits}
    assert "data/immich" in paths
    assert "data/immich/db" in paths
    assert "data/immich/upload" in paths
    # The audit does not walk the tree.
    assert "data/immich/db/global" not in paths
