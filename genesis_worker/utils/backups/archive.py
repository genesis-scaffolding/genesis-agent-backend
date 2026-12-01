"""The archive: builder, manifest, file index, verification, extraction (ADR-050).

Built with Python's ``tarfile`` — no new dependency, hermetically
testable, and it records uid / gid / mode.

The layout is one directory per mounted thing (docker-volume-backup's
convention), one node archive per run:

```
backup-2026-11-23T14-30-00.tar.gz
  manifest.json            # run metadata, the scope, the file index
  data/<slug>/…
  config/<slug>/…
  config/services/<name>.overrides.json
  state/<slug>/…
  extras/<n>/…
```

``manifest.json`` carries the run id, the timestamp, the hostname, the
worker version, the scope, the per-service file counts and byte
totals, and the file index — one entry per file with its archive
relative path, its size and its sha256.

The archive's *own* sha256 cannot live inside the archive (it is the
digest of the file that holds it), so it is computed after the file is
closed and recorded in the state index and the run report.
"""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .scope import ScopeEntry

MANIFEST_NAME = "manifest.json"
MANIFEST_SCHEMA_VERSION = 1
_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class ArchiveFile:
    """One file in the index."""

    path: str
    size: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256}


@dataclass(frozen=True)
class ArchiveBuildResult:
    """What a build produced, before the file is renamed into place."""

    path: Path
    files: tuple[ArchiveFile, ...]
    total_bytes: int
    payload_sha256: str
    created_at: str
    per_service: dict[str, dict[str, int]]


@dataclass(frozen=True)
class VerificationResult:
    """The outcome of re-reading the archive and checking every digest."""

    ok: bool
    checked: int
    problems: tuple[str, ...] = ()


def sha256_file(path: Path) -> str:
    """The sha256 of a file's bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_stream(fileobj: Any) -> Any:
    """Wrap a file object so the bytes read through it are hashed."""

    class _HashingReader:
        def __init__(self, wrapped: Any) -> None:
            self._wrapped = wrapped
            self.digest = hashlib.sha256()

        def read(self, size: int = -1) -> bytes:
            data = self._wrapped.read(size)
            if data:
                self.digest.update(data)
            return data

    return _HashingReader(fileobj)


def _matches(relative: str, patterns: Sequence[str]) -> bool:
    """Whether ``relative`` is excluded by any pattern.

    A pattern ending in ``/**`` also excludes the directory itself, so
    the whole subtree is skipped rather than an empty directory left
    behind.
    """
    import fnmatch

    for pattern in patterns:
        if fnmatch.fnmatch(relative, pattern):
            return True
        if pattern.endswith("/**") and fnmatch.fnmatch(relative, pattern[:-3].rstrip("/")):
            return True
    return False


def _excludes_whole_dir(archive_path: str, patterns: Sequence[str]) -> bool:
    """Whether every file under ``archive_path`` is excluded.

    ``**/installs/**`` excludes everything under ``…/installs`` — so the
    directory itself can be carried over in one move instead of file by
    file.
    """
    import fnmatch

    for pattern in patterns:
        if not pattern.endswith("/**"):
            continue
        prefix = pattern[:-3]
        if fnmatch.fnmatch(archive_path, prefix) or fnmatch.fnmatch(archive_path, f"{prefix}/**"):
            return True
    return False


def excluded_paths_under(
    root: Path, archive_path: str, patterns: Sequence[str]
) -> list[tuple[str, bool]]:
    """The paths under ``root`` that the exclude patterns kept out of the archive.

    Returns ``(path relative to ``root``, is a directory)`` pairs. The
    rule mirrors the builder's exactly: a file is excluded when its
    *archive-relative* path matches, and a directory is excluded as a
    whole when every file under it is.
    """
    out: list[tuple[str, bool]] = []
    if not root.is_dir() or root.is_symlink():
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        rel_dir = str(current.relative_to(root)).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        keep: list[str] = []
        for name in sorted(dirnames):
            rel = f"{rel_dir}/{name}".lstrip("/")
            arc = f"{archive_path}/{rel}"
            if _excludes_whole_dir(arc, patterns):
                out.append((rel, True))
                continue
            child = current / name
            if child.is_symlink():
                continue  # a symlink is archived as a symlink — it is not excluded
            keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}".lstrip("/")
            arc = f"{archive_path}/{rel}"
            if _matches(arc, patterns):
                out.append((rel, False))
    return out


def _walk(root: Path, exclude_globs: Sequence[str]) -> Iterator[tuple[Path, str]]:
    """Yield ``(path, path relative to the root)`` for every file under ``root``.

    Symlinks are archived as symlinks, not followed: a link into the
    model vault must not pull the vault into the archive, and a link
    cycle must not hang the walk. A file root yields itself with an
    empty relative path.
    """
    if root.is_file() or root.is_symlink():
        yield root, ""
        return
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        rel_dir = str(current.relative_to(root)).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        keep: list[str] = []
        for name in sorted(dirnames):
            rel = f"{rel_dir}/{name}".lstrip("/")
            if _matches(rel, exclude_globs):
                continue
            child = current / name
            if child.is_symlink():
                yield child, rel
                continue
            keep.append(name)
        dirnames[:] = keep
        for name in sorted(filenames):
            path = current / name
            rel = f"{rel_dir}/{name}".lstrip("/")
            if _matches(rel, exclude_globs):
                continue
            yield path, rel


def build_archive(
    entries: Sequence[ScopeEntry],
    dest_path: Path,
    *,
    run_id: str,
    hostname: str,
    worker_version: str,
    exclude_globs: Sequence[str] = (),
    created_at: str,
) -> ArchiveBuildResult:
    """Build the archive at ``dest_path``.

    The caller owns the file name and the rename into place; this
    function only writes. It returns the file index and the payload
    digest so the caller can verify the result before publishing it.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    files: list[ArchiveFile] = []
    per_service: dict[str, dict[str, int]] = {}
    scope_payload = [entry.to_dict() for entry in entries]

    with tarfile.open(dest_path, "w:gz") as tar:
        for entry in entries:
            source = entry.source
            if not source.exists():
                continue
            is_file_entry = source.is_file() or source.is_symlink()
            if is_file_entry and _matches(entry.archive_path, exclude_globs):
                continue
            for path, relative in _walk(source, exclude_globs):
                arcname = (
                    entry.archive_path if is_file_entry else f"{entry.archive_path}/{relative}"
                )
                if _matches(arcname, exclude_globs):
                    continue
                info = tar.gettarinfo(str(path), arcname=arcname)
                if info.isreg():
                    with open(path, "rb") as fh:
                        reader = _hash_stream(fh)
                        tar.addfile(info, reader)  # type: ignore[arg-type]
                        digest = reader.digest.hexdigest()
                        size = info.size
                else:
                    # A symlink or a directory: the link target is not
                    # copied, so there is no content to digest.
                    tar.addfile(info)
                    digest = ""
                    size = 0
                files.append(ArchiveFile(path=arcname, size=size, sha256=digest))
                stats = per_service.setdefault(entry.label, {"files": 0, "bytes": 0})
                stats["files"] += 1
                stats["bytes"] += size

        payload_sha256 = _payload_digest(files)
        manifest = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "run_id": run_id,
            "created_at": created_at,
            "hostname": hostname,
            "worker_version": worker_version,
            "exclude_globs": list(exclude_globs),
            "scope": scope_payload,
            "services": per_service,
            "total_bytes": sum(f.size for f in files),
            "file_count": len(files),
            "payload_sha256": payload_sha256,
            "files": [f.to_dict() for f in files],
        }
        raw = json.dumps(manifest, indent=2, sort_keys=True).encode()
        info = tarfile.TarInfo(MANIFEST_NAME)
        info.size = len(raw)
        info.mode = 0o600
        import io

        tar.addfile(info, io.BytesIO(raw))

    return ArchiveBuildResult(
        path=dest_path,
        files=tuple(files),
        total_bytes=sum(f.size for f in files),
        payload_sha256=payload_sha256,
        created_at=created_at,
        per_service=per_service,
    )


def _payload_digest(files: Iterable[ArchiveFile]) -> str:
    """A stable digest over the payload's per-file digests."""
    digest = hashlib.sha256()
    for entry in sorted(files, key=lambda f: f.path):
        digest.update(entry.path.encode())
        digest.update(b"\0")
        digest.update(entry.sha256.encode())
        digest.update(b"\0")
    return digest.hexdigest()


def read_manifest(archive_path: Path) -> dict[str, Any]:
    """Read ``manifest.json`` out of an archive."""
    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            try:
                member = tar.getmember(MANIFEST_NAME)
            except KeyError as exc:
                raise ValueError(
                    f"{archive_path.name} is not a backup archive: no {MANIFEST_NAME}"
                ) from exc
            handle = tar.extractfile(member)
            if handle is None:
                raise ValueError(f"{archive_path.name} has an unreadable {MANIFEST_NAME}")
            raw = handle.read()
    except tarfile.TarError as exc:
        raise ValueError(f"{archive_path.name} is not a readable archive: {exc}") from exc
    try:
        manifest = json.loads(raw.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{archive_path.name} has a malformed {MANIFEST_NAME}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise TypeError(f"{archive_path.name} has a malformed {MANIFEST_NAME}: not an object")
    return manifest


def verify_archive(
    archive_path: Path, expected: Sequence[ArchiveFile] | None = None
) -> VerificationResult:
    """Re-read the archive and check every indexed file against its digest.

    A mismatch fails the run: the temporary file is deleted, nothing is
    rotated, and the report says so.
    """
    problems: list[str] = []
    checked = 0
    try:
        manifest = read_manifest(archive_path)
    except (TypeError, ValueError) as exc:
        return VerificationResult(ok=False, checked=0, problems=(str(exc),))

    indexed_raw = manifest.get("files")
    indexed: list[ArchiveFile] = []
    if isinstance(indexed_raw, list):
        for raw in indexed_raw:
            if not isinstance(raw, dict):
                continue
            indexed.append(
                ArchiveFile(
                    path=str(raw.get("path", "")),
                    size=int(raw.get("size", 0) or 0),
                    sha256=str(raw.get("sha256", "")),
                )
            )

    if expected is not None:
        expected_by_path = {f.path: f for f in expected}
        indexed_by_path = {f.path: f for f in indexed}
        for path in sorted(set(expected_by_path) - set(indexed_by_path)):
            problems.append(f"{path}: missing from the archive's index")
        for path in sorted(set(indexed_by_path) - set(expected_by_path)):
            problems.append(f"{path}: in the archive's index but not in the build result")

    try:
        with tarfile.open(archive_path, "r:gz") as tar:
            members = {m.name: m for m in tar.getmembers()}
            for entry in indexed:
                member = members.get(entry.path)
                if member is None:
                    problems.append(f"{entry.path}: missing from the archive")
                    continue
                if not member.isreg():
                    continue
                handle = tar.extractfile(member)
                if handle is None:
                    problems.append(f"{entry.path}: unreadable in the archive")
                    continue
                digest = hashlib.sha256()
                while True:
                    chunk = handle.read(_CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                checked += 1
                if digest.hexdigest() != entry.sha256:
                    problems.append(f"{entry.path}: digest mismatch")
    except tarfile.TarError as exc:
        return VerificationResult(
            ok=False, checked=checked, problems=(*problems, f"unreadable archive: {exc}")
        )

    payload = _payload_digest(indexed)
    recorded = manifest.get("payload_sha256")
    if isinstance(recorded, str) and recorded and recorded != payload:
        problems.append("payload digest mismatch")

    return VerificationResult(ok=not problems, checked=checked, problems=tuple(problems))


def extract_archive(archive_path: Path, dest_dir: Path) -> dict[str, Any]:
    """Extract an archive into ``dest_dir`` and return its manifest.

    Member paths are validated: an archive that tries to write outside
    the destination is refused rather than extracted.
    """
    manifest = read_manifest(archive_path)
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "r:gz") as tar:
        for member in tar.getmembers():
            target = (dest_dir / member.name).resolve()
            try:
                target.relative_to(dest_dir.resolve())
            except ValueError as exc:
                raise ValueError(
                    f"{archive_path.name} contains an unsafe path: {member.name}"
                ) from exc
        # The ``tar`` filter keeps the archived modes, symlinks and
        # mtimes; the path check above is what this archive needs, and the
        # ``data`` filter would reject a symlink into the model vault.
        try:
            tar.extractall(dest_dir, filter="tar")
        except TypeError:  # pragma: no cover — Python < 3.11.4 has no filter kwarg
            tar.extractall(dest_dir)
    return manifest


__all__ = [
    "MANIFEST_NAME",
    "MANIFEST_SCHEMA_VERSION",
    "ArchiveBuildResult",
    "ArchiveFile",
    "VerificationResult",
    "build_archive",
    "excluded_paths_under",
    "extract_archive",
    "read_manifest",
    "sha256_file",
    "verify_archive",
]
