"""The scope derivation (ADR-050).

The scope is derived from the service registry's layout and narrowed by
the settings — no shipped spec changes, and a service added tomorrow is
covered by the next run.
"""

from __future__ import annotations

from pathlib import Path

from genesis_worker.utils.backups.scope import (
    KIND_CONFIG,
    KIND_CONFIG_SIDECAR,
    KIND_DATA,
    KIND_EXTRA,
    KIND_STATE,
    ServiceRoots,
    resolve_scope,
)
from genesis_worker.utils.backups.settings import BackupScopeSettings


def _roots(tmp_path: Path, name: str = "vaultwarden") -> ServiceRoots:
    slug = name.replace("_", "-")
    return ServiceRoots(
        name=name,
        slug=slug,
        data_dir=tmp_path / "data" / slug,
        config_dir=tmp_path / "config" / slug,
        state_dir=tmp_path / "state" / slug,
        overrides_path=tmp_path / "config" / "services" / f"{name}.overrides.json",
    )


def test_enabled_service_yields_its_three_roots(tmp_path: Path) -> None:
    entries = resolve_scope(
        [_roots(tmp_path)],
        BackupScopeSettings(),
        enabled=["vaultwarden"],
    )
    kinds = {(e.kind, e.archive_path) for e in entries}
    assert (KIND_DATA, "data/vaultwarden") in kinds
    assert (KIND_CONFIG, "config/vaultwarden") in kinds
    assert (KIND_STATE, "state/vaultwarden") in kinds


def test_the_override_sidecar_is_an_entry_when_it_exists(tmp_path: Path) -> None:
    roots = _roots(tmp_path)
    sidecar = roots.overrides_path
    assert sidecar is not None
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("{}")
    entries = resolve_scope([roots], BackupScopeSettings(), enabled=["vaultwarden"])
    sidecars = [e for e in entries if e.kind == KIND_CONFIG_SIDECAR]
    assert len(sidecars) == 1
    assert sidecars[0].archive_path == "config/services/vaultwarden.overrides.json"


def test_a_missing_override_sidecar_is_not_an_entry(tmp_path: Path) -> None:
    entries = resolve_scope(
        [_roots(tmp_path)],
        BackupScopeSettings(),
        enabled=["vaultwarden"],
    )
    assert not [e for e in entries if e.kind == KIND_CONFIG_SIDECAR]


def test_a_disabled_service_yields_no_entries(tmp_path: Path) -> None:
    entries = resolve_scope(
        [_roots(tmp_path)],
        BackupScopeSettings(),
        enabled=[],
    )
    assert entries == []


def test_the_include_list_narrows_the_scope(tmp_path: Path) -> None:
    entries = resolve_scope(
        [_roots(tmp_path, "vaultwarden"), _roots(tmp_path, "paperless")],
        BackupScopeSettings(services_include=("vaultwarden",)),
        enabled=["vaultwarden", "paperless"],
    )
    labels = {e.label for e in entries}
    assert labels == {"vaultwarden"}


def test_the_exclude_list_removes_a_service(tmp_path: Path) -> None:
    entries = resolve_scope(
        [_roots(tmp_path, "vaultwarden"), _roots(tmp_path, "paperless")],
        BackupScopeSettings(services_exclude=("paperless",)),
        enabled=["vaultwarden", "paperless"],
    )
    labels = {e.label for e in entries}
    assert labels == {"vaultwarden"}


def test_extra_paths_become_extras_entries(tmp_path: Path) -> None:
    extra = tmp_path / "srv" / "extra"
    entries = resolve_scope(
        [],
        BackupScopeSettings(include_paths=(str(extra),)),
        enabled=[],
    )
    assert len(entries) == 1
    assert entries[0].kind == KIND_EXTRA
    assert entries[0].archive_path == "extras/0"
    assert entries[0].source == extra


def test_the_vault_opt_in_adds_extra_entries(tmp_path: Path) -> None:
    vault = tmp_path / "models"
    entries = resolve_scope(
        [],
        BackupScopeSettings(include_vaults=True),
        enabled=[],
        vault_paths=[vault],
    )
    assert [e.archive_path for e in entries] == ["extras/0"]
    assert entries[0].source == vault


def test_the_vaults_are_out_of_the_scope_by_default(tmp_path: Path) -> None:
    entries = resolve_scope(
        [_roots(tmp_path)],
        BackupScopeSettings(),
        enabled=["vaultwarden"],
        vault_paths=[tmp_path / "models"],
    )
    assert not [e for e in entries if e.kind == KIND_EXTRA]


def test_the_node_level_state_files_are_never_in_the_scope(tmp_path: Path) -> None:
    """``enabled_services.yaml`` and friends are the worker's live bookkeeping."""
    state_dir = tmp_path / "state"
    (state_dir / "vaultwarden").mkdir(parents=True)
    (state_dir / "enabled_services.yaml").write_text("enabled:\n  - vaultwarden\n")
    (state_dir / "port_allocations.yaml").write_text("allocations: {}\n")
    (state_dir / "catalog.json").write_text("{}")

    entries = resolve_scope(
        [_roots(tmp_path)],
        BackupScopeSettings(),
        enabled=["vaultwarden"],
    )
    sources = {e.source for e in entries}
    assert state_dir / "enabled_services.yaml" not in sources
    assert state_dir / "port_allocations.yaml" not in sources
    assert state_dir / "catalog.json" not in sources


def test_a_service_cache_is_never_its_own_scope_entry(tmp_path: Path) -> None:
    """The model cache is inside the data dir — it is never a scope entry.

    The scope is the service's roots; what the excludes leave out of
    them is the archive builder's business.
    """
    roots = _roots(tmp_path)
    roots.data_dir.mkdir(parents=True)
    (roots.data_dir / "ml-cache").mkdir()
    (roots.data_dir / "ml-cache" / "model.bin").write_bytes(b"weights")

    entries = resolve_scope([roots], BackupScopeSettings(), enabled=["vaultwarden"])

    sources = {str(entry.source) for entry in entries}
    assert str(roots.data_dir / "ml-cache") not in sources
