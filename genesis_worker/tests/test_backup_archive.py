"""The archive: layout, manifest, file index, exclusions, verification (ADR-050)."""

from __future__ import annotations

import builtins
import os
import tarfile
from pathlib import Path

import pytest

from genesis_worker.utils.backups import archive as archive_module
from genesis_worker.utils.backups.archive import (
    MANIFEST_NAME,
    ArchiveBuildResult,
    build_archive,
    extract_archive,
    path_glob_excluded,
    path_glob_match,
    read_manifest,
    sha256_file,
    verify_archive,
)
from genesis_worker.utils.backups.scope import ScopeEntry


def _entry(source: Path, archive_path: str, kind: str = "data") -> ScopeEntry:
    return ScopeEntry(
        kind=kind, label=archive_path.split("/")[-1], source=source, archive_path=archive_path
    )


def _tree(root: Path) -> dict[str, bytes]:
    """Every file under ``root``, keyed by its relative path."""
    out: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            out[str(path.relative_to(root))] = path.read_bytes()
    return out


def _build(
    tmp_path: Path, entries: list[ScopeEntry], exclude_globs=()
) -> tuple[Path, ArchiveBuildResult]:
    dest = tmp_path / "backup.tar.gz"
    result = build_archive(
        entries,
        dest,
        run_id="2026-11-23T14-30-00",
        hostname="test-host",
        worker_version="0.1.0",
        exclude_globs=exclude_globs,
        created_at="2026-11-23T14:30:00+00:00",
    )
    return dest, result


def _tamper(archive: Path, member_name: str, payload: bytes) -> None:
    """Rewrite one member's content in place, leaving the manifest alone."""
    import io

    tmp = archive.with_name(archive.name + ".tmp")
    with tarfile.open(archive, "r:gz") as src, tarfile.open(tmp, "w:gz") as dst:
        for member in src.getmembers():
            if member.name == member_name:
                info = tarfile.TarInfo(member.name)
                info.size = len(payload)
                dst.addfile(info, io.BytesIO(payload))
                continue
            if member.isreg():
                handle = src.extractfile(member)
                dst.addfile(member, io.BytesIO(handle.read() if handle else b""))
                continue
            dst.addfile(member)
    tmp.replace(archive)


def test_the_archive_holds_the_scope_tree_and_the_manifest(tmp_path: Path) -> None:
    data = tmp_path / "data" / "vaultwarden"
    (data / "db").mkdir(parents=True)
    (data / "db" / "vault.db").write_bytes(b"sqlite")
    (data / "config.json").write_bytes(b"{}")

    dest, _ = _build(tmp_path, [_entry(data, "data/vaultwarden")])
    with tarfile.open(dest, "r:gz") as tar:
        names = set(tar.getnames())
    assert MANIFEST_NAME in names
    assert "data/vaultwarden/db/vault.db" in names
    assert "data/vaultwarden/config.json" in names


def test_the_manifest_carries_the_run_metadata_and_the_scope(tmp_path: Path) -> None:
    data = tmp_path / "data" / "vaultwarden"
    data.mkdir(parents=True)
    (data / "vault.db").write_bytes(b"sqlite")

    dest, _ = _build(tmp_path, [_entry(data, "data/vaultwarden")])
    manifest = read_manifest(dest)
    assert manifest["run_id"] == "2026-11-23T14-30-00"
    assert manifest["hostname"] == "test-host"
    assert manifest["worker_version"] == "0.1.0"
    assert manifest["created_at"] == "2026-11-23T14:30:00+00:00"
    assert manifest["scope"][0]["archive_path"] == "data/vaultwarden"
    assert manifest["services"]["vaultwarden"]["files"] == 1
    assert manifest["services"]["vaultwarden"]["bytes"] == len(b"sqlite")


def test_the_file_index_carries_a_digest_per_file(tmp_path: Path) -> None:
    data = tmp_path / "data" / "vaultwarden"
    data.mkdir(parents=True)
    (data / "vault.db").write_bytes(b"sqlite")

    dest, built = _build(tmp_path, [_entry(data, "data/vaultwarden")])
    manifest = read_manifest(dest)
    indexed = {f["path"]: f for f in manifest["files"]}
    assert "data/vaultwarden/vault.db" in indexed
    assert indexed["data/vaultwarden/vault.db"]["size"] == len(b"sqlite")
    assert indexed["data/vaultwarden/vault.db"]["sha256"] == sha256_file(data / "vault.db")
    assert len(built.files) == 1


def test_the_exclusions_drop_installs_cache_and_logs(tmp_path: Path) -> None:
    data = tmp_path / "data" / "vaultwarden"
    (data / "installs" / "1.2.3").mkdir(parents=True)
    (data / "installs" / "1.2.3" / "binary").write_bytes(b"bin")
    (data / "cache").mkdir(parents=True)
    (data / "cache" / "blob").write_bytes(b"blob")
    (data / "app.log").write_bytes(b"log")
    (data / "vault.db").write_bytes(b"sqlite")

    dest, _ = _build(
        tmp_path,
        [_entry(data, "data/vaultwarden")],
        exclude_globs=("**/installs/**", "**/cache/**", "**/*.log"),
    )
    with tarfile.open(dest, "r:gz") as tar:
        names = set(tar.getnames())
    assert "data/vaultwarden/vault.db" in names
    assert not [n for n in names if "installs" in n]
    assert not [n for n in names if "cache" in n]
    assert not [n for n in names if n.endswith(".log")]


def test_the_build_extract_round_trip_is_identical(tmp_path: Path) -> None:
    data = tmp_path / "data" / "vaultwarden"
    (data / "db").mkdir(parents=True)
    (data / "db" / "vault.db").write_bytes(b"sqlite")
    (data / "config.json").write_bytes(b"{}")

    dest, _ = _build(tmp_path, [_entry(data, "data/vaultwarden")])
    scratch = tmp_path / "scratch"
    extract_archive(dest, scratch)
    assert _tree(scratch / "data" / "vaultwarden") == _tree(data)


def test_verification_passes_on_a_fresh_archive(tmp_path: Path) -> None:
    data = tmp_path / "data" / "vaultwarden"
    data.mkdir(parents=True)
    (data / "vault.db").write_bytes(b"sqlite")

    dest, built = _build(tmp_path, [_entry(data, "data/vaultwarden")])
    result = verify_archive(dest, built.files)
    assert result.ok, result.problems
    assert result.checked == 1


def test_verification_catches_a_corrupted_member(tmp_path: Path) -> None:
    data = tmp_path / "data" / "vaultwarden"
    data.mkdir(parents=True)
    (data / "vault.db").write_bytes(b"sqlite")

    dest, built = _build(tmp_path, [_entry(data, "data/vaultwarden")])
    _tamper(dest, "data/vaultwarden/vault.db", b"tampered")

    result = verify_archive(dest, built.files)
    assert not result.ok
    assert any("digest mismatch" in p for p in result.problems)


def test_verification_reports_a_missing_file(tmp_path: Path) -> None:
    from genesis_worker.utils.backups.archive import ArchiveFile

    data = tmp_path / "data" / "vaultwarden"
    data.mkdir(parents=True)
    (data / "vault.db").write_bytes(b"sqlite")

    dest, _ = _build(tmp_path, [_entry(data, "data/vaultwarden")])
    result = verify_archive(
        dest, [ArchiveFile(path="data/vaultwarden/absent.db", size=1, sha256="x")]
    )
    assert not result.ok
    assert any("absent.db" in p for p in result.problems)


def test_reading_the_manifest_of_a_foreign_archive_fails(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign.tar.gz"
    with tarfile.open(foreign, "w:gz") as tar:
        info = tarfile.TarInfo("hello.txt")
        info.size = 5
        import io

        tar.addfile(info, io.BytesIO(b"hello"))
    try:
        read_manifest(foreign)
    except ValueError as exc:
        assert "not a backup archive" in str(exc)
    else:  # pragma: no cover — the read must fail
        raise AssertionError("a foreign archive must not read as a backup archive")


def test_the_extraction_refuses_a_path_that_escapes(tmp_path: Path) -> None:
    hostile = tmp_path / "hostile.tar.gz"
    with tarfile.open(hostile, "w:gz") as tar:
        import io

        manifest = b'{"schema_version": 1, "scope": []}'
        info = tarfile.TarInfo(MANIFEST_NAME)
        info.size = len(manifest)
        tar.addfile(info, io.BytesIO(manifest))
        info = tarfile.TarInfo("../escaped.txt")
        info.size = 3
        tar.addfile(info, io.BytesIO(b"bad"))
    try:
        extract_archive(hostile, tmp_path / "scratch")
    except ValueError as exc:
        assert "unsafe path" in str(exc)
    else:  # pragma: no cover — the extraction must fail
        raise AssertionError("an archive that escapes the destination must be refused")


def test_a_symlink_is_archived_as_a_symlink(tmp_path: Path) -> None:
    """A link into the model vault must not pull the vault into the archive."""
    data = tmp_path / "data" / "comfyui"
    data.mkdir(parents=True)
    (data / "model.safetensors").symlink_to(tmp_path / "outside.bin")

    dest, _ = _build(tmp_path, [_entry(data, "data/comfyui")])
    with tarfile.open(dest, "r:gz") as tar:
        member = tar.getmember("data/comfyui/model.safetensors")
    assert member.issym()


# --- the ownership rules (ADR-050 §9) ---------------------------------------


def _block_reading(monkeypatch: pytest.MonkeyPatch, blocked: Path) -> None:
    """Make the builder's ``open`` fail for one path, whoever the reader is.

    The test does not depend on the suite's uid: a permission error is
    simulated, so it holds as root too.
    """
    real_open = builtins.open

    def fake_open(file, *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(file) == str(blocked):
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(archive_module, "open", fake_open, raising=False)


def _block_listing(monkeypatch: pytest.MonkeyPatch, blocked: Path) -> None:
    """Make the walk's ``scandir`` fail for one directory, whoever the reader is.

    ``os.walk`` resolves ``scandir`` from the ``os`` module globals at
    call time, so patching it there reaches the walk. The permission
    error is simulated, so the case holds as root too.
    """
    real_scandir = os.scandir

    def fake_scandir(path=".", *args, **kwargs):  # type: ignore[no-untyped-def]
        if str(path) == str(blocked):
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", fake_scandir)


def test_an_unreadable_file_is_skipped_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The build does not die on a file it cannot read — it names it.

    This is the failure the round-2 implementation had: the archive
    build aborted on a root-owned ``0600`` file and the node's backup
    was lost with it.
    """
    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    (data / "config.json").write_bytes(b"{}")
    blocked = data / "trees.json"
    blocked.write_bytes(b"{}")

    _block_reading(monkeypatch, blocked)

    dest, built = _build(tmp_path, [_entry(data, "data/immich")])

    # The build completed and the archive is usable.
    manifest = read_manifest(dest)
    assert manifest["complete"] is False
    assert manifest["schema_version"] == 2
    skipped = manifest["skipped"]
    assert len(skipped) == 1
    assert skipped[0]["path"] == "data/immich/trees.json"
    assert skipped[0]["reason"] == "permission denied"
    assert skipped[0]["source"].endswith("trees.json")
    # The rest of the tree is in the archive.
    assert "data/immich/config.json" in {f.path for f in built.files}
    assert verify_archive(dest, built.files).ok


def test_an_unreadable_directory_is_recorded_not_dropped(tmp_path: Path) -> None:
    """An unreadable directory must not vanish from the archive silently.

    ``os.walk`` swallows the error and does not yield the directory —
    the archive would look complete and hold no database.
    """
    if os.getuid() == 0:
        pytest.skip("root reads a 0000 directory — the case needs a non-root reader")

    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    (data / "config.json").write_bytes(b"{}")
    cluster = data / "db"
    cluster.mkdir()
    (cluster / "PG_VERSION").write_bytes(b"16")
    cluster.chmod(0o000)
    try:
        dest, built = _build(tmp_path, [_entry(data, "data/immich")])
    finally:
        cluster.chmod(0o700)

    manifest = read_manifest(dest)
    assert manifest["complete"] is False
    skipped = manifest["skipped"]
    assert [item["path"] for item in skipped] == ["data/immich/db"]
    assert skipped[0]["reason"] == "permission denied"
    # The rest of the tree is archived.
    assert "data/immich/config.json" in {f.path for f in built.files}


def test_an_unlistable_directory_is_recorded_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The silent-loss case, gated whoever runs the suite.

    This is the headline fix's gate: a directory the worker cannot list
    must be *recorded*, not dropped by ``os.walk``'s swallowed error.
    """
    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    (data / "config.json").write_bytes(b"{}")
    cluster = data / "db"
    cluster.mkdir()
    (cluster / "PG_VERSION").write_bytes(b"16")

    _block_listing(monkeypatch, cluster)

    dest, built = _build(tmp_path, [_entry(data, "data/immich")])

    manifest = read_manifest(dest)
    assert manifest["complete"] is False
    skipped = manifest["skipped"]
    assert [item["path"] for item in skipped] == ["data/immich/db"]
    assert skipped[0]["reason"] == "permission denied"
    # The cluster's content is not in the archive — and the archive says
    # so instead of pretending it is whole.
    assert "data/immich/db/PG_VERSION" not in {f.path for f in built.files}
    assert "data/immich/config.json" in {f.path for f in built.files}


def test_the_path_glob_matches_a_top_level_directory() -> None:
    """``**/cache/**`` matches ``cache/x`` — ``fnmatch`` did not."""
    assert path_glob_match("cache/x", "**/cache/**")
    assert path_glob_match("data/svc/cache/x", "**/cache/**")
    assert not path_glob_match("data/svc/caches/x", "**/cache/**")
    assert path_glob_match("app.log", "**/*.log")
    assert path_glob_match("data/svc/app.log", "**/*.log")
    assert not path_glob_match("app.log.bak", "**/*.log")
    assert not path_glob_match("data/svc/app.log", "*.log")
    # A pattern ending in ``/**`` covers the directory itself, so the
    # subtree is pruned rather than left as an empty directory.
    assert path_glob_excluded("cache", ("**/cache/**",))
    assert path_glob_excluded("data/svc/cache", ("**/cache/**",))
    assert not path_glob_excluded("caches", ("**/cache/**",))


def test_an_excluded_directory_is_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pattern ending in ``/**`` prunes the directory itself.

    The excluded subtree is not walked at all — the builder never opens
    a file inside it, so a model cache full of root-owned ``0600`` files
    cannot break the archive.
    """
    data = tmp_path / "data" / "immich"
    (data / "ml-cache").mkdir(parents=True)
    locked = data / "ml-cache" / "model.json"
    locked.write_bytes(b"{}")
    (data / "config.json").write_bytes(b"{}")

    _block_reading(monkeypatch, locked)

    dest, built = _build(
        tmp_path,
        [_entry(data, "data/immich")],
        exclude_globs=("**/ml-cache/**",),
    )

    manifest = read_manifest(dest)
    assert manifest["skipped"] == []
    assert manifest["complete"] is True
    with tarfile.open(dest, "r:gz") as tar:
        names = set(tar.getnames())
    assert not [name for name in names if "ml-cache" in name]
    assert "data/immich/config.json" in names
    assert "data/immich/ml-cache/model.json" not in {f.path for f in built.files}


def test_an_unreadable_file_is_recorded_not_dropped(tmp_path: Path) -> None:
    """A file the worker cannot read is skipped — and named.

    The round-2 build died on exactly this: a root-owned ``0600`` file
    in a container's model cache.
    """
    if os.getuid() == 0:
        pytest.skip("root reads a 0000 file — the case needs a non-root reader")

    data = tmp_path / "data" / "immich"
    data.mkdir(parents=True)
    (data / "config.json").write_bytes(b"{}")
    locked = data / "trees.json"
    locked.write_bytes(b"{}")
    locked.chmod(0o000)
    try:
        dest, built = _build(tmp_path, [_entry(data, "data/immich")])
    finally:
        locked.chmod(0o600)

    manifest = read_manifest(dest)
    assert manifest["complete"] is False
    skipped = manifest["skipped"]
    assert [item["path"] for item in skipped] == ["data/immich/trees.json"]
    assert skipped[0]["reason"] == "permission denied"
    # The rest of the tree is archived.
    assert "data/immich/config.json" in {f.path for f in built.files}
    assert verify_archive(dest, built.files).ok
