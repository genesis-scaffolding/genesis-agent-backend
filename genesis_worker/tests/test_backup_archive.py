"""The archive: layout, manifest, file index, exclusions, verification (ADR-050)."""

from __future__ import annotations

import tarfile
from pathlib import Path

from genesis_worker.utils.backups.archive import (
    MANIFEST_NAME,
    ArchiveBuildResult,
    build_archive,
    extract_archive,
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
