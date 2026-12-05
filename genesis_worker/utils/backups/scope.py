"""The backup scope — what a run archives (ADR-050).

The scope is **derived**, not declared: every enabled service's data,
config and state roots, taken from the service registry's layout. No
shipped spec changes, and a service added tomorrow is covered by the
next run without anyone editing a YAML.

The node-level state files (``enabled_services.yaml``,
``port_allocations.yaml``, ``catalog.json``) are deliberately **not**
in the scope: they are the worker's live bookkeeping, and restoring
them would fight the live state rather than restore it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .settings import BackupScopeSettings

# The entry kinds. The archive path is derived from them.
KIND_DATA = "data"
KIND_CONFIG = "config"
KIND_CONFIG_SIDECAR = "config_sidecar"
KIND_STATE = "state"
KIND_EXTRA = "extra"


@dataclass(frozen=True)
class ScopeEntry:
    """One thing the archive covers."""

    kind: str
    label: str
    source: Path
    archive_path: str

    def to_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "label": self.label,
            "source": str(self.source),
            "archive_path": self.archive_path,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, str]) -> ScopeEntry:
        return cls(
            kind=str(raw.get("kind", "")),
            label=str(raw.get("label", "")),
            source=Path(str(raw.get("source", ""))),
            archive_path=str(raw.get("archive_path", "")),
        )


@dataclass(frozen=True)
class ServiceRoots:
    """One service's worker-side directories."""

    name: str
    slug: str
    data_dir: Path
    config_dir: Path
    state_dir: Path
    overrides_path: Path | None = None


def _slug(name: str) -> str:
    """The directory segment the worker scopes a service's paths by."""
    return name.replace("_", "-")


def resolve_scope(
    roots: Sequence[ServiceRoots],
    settings: BackupScopeSettings,
    *,
    enabled: Sequence[str],
    vault_paths: Sequence[Path] = (),
) -> list[ScopeEntry]:
    """The scope entries for one run.

    ``enabled`` is the worker's enabled-service set — a service the
    operator disabled is not backed up. ``settings.services_include``
    narrows it further (empty means "all enabled"), and
    ``settings.services_exclude`` removes from it.

    ``vault_paths`` are the opted-in vaults; they land under
    ``extras/<n>/`` like every other extra path, so a named volume can
    occupy the same prefix later without a format change. They are only
    added when ``settings.include_vaults`` is set.
    """
    enabled_set = set(enabled)
    selected: list[ServiceRoots] = []
    for root in roots:
        if root.name not in enabled_set:
            continue
        if settings.services_include and root.name not in settings.services_include:
            continue
        if root.name in settings.services_exclude:
            continue
        selected.append(root)

    entries: list[ScopeEntry] = []
    for root in selected:
        entries.append(
            ScopeEntry(
                kind=KIND_DATA,
                label=root.slug,
                source=root.data_dir,
                archive_path=f"data/{root.slug}",
            )
        )
        entries.append(
            ScopeEntry(
                kind=KIND_CONFIG,
                label=root.slug,
                source=root.config_dir,
                archive_path=f"config/{root.slug}",
            )
        )
        if root.overrides_path is not None and root.overrides_path.is_file():
            entries.append(
                ScopeEntry(
                    kind=KIND_CONFIG_SIDECAR,
                    label=root.slug,
                    source=root.overrides_path,
                    archive_path=f"config/services/{root.overrides_path.name}",
                )
            )
        entries.append(
            ScopeEntry(
                kind=KIND_STATE,
                label=root.slug,
                source=root.state_dir,
                archive_path=f"state/{root.slug}",
            )
        )

    index = 0
    for path in settings.include_paths:
        entries.append(
            ScopeEntry(
                kind=KIND_EXTRA,
                label=Path(path).name or f"extra-{index}",
                source=Path(path),
                archive_path=f"extras/{index}",
            )
        )
        index += 1
    if settings.include_vaults:
        for path in vault_paths:
            entries.append(
                ScopeEntry(
                    kind=KIND_EXTRA,
                    label=Path(path).name or f"vault-{index}",
                    source=Path(path),
                    archive_path=f"extras/{index}",
                )
            )
            index += 1
    return entries


def scope_bytes(entries: Sequence[ScopeEntry], *, max_files: int = 20000) -> int:
    """The rough size of the scope — the estimate the operator sees.

    The walk is capped: a node with a photo library in a service's data
    dir would otherwise cost the Settings page a full directory scan on
    every render. The number is an estimate, not an exact total.
    """
    total = 0
    seen = 0
    for entry in entries:
        source = entry.source
        if source.is_file():
            try:
                total += source.stat().st_size
            except OSError:
                continue
            continue
        if not source.is_dir():
            continue
        for path in source.rglob("*"):
            seen += 1
            if seen > max_files:
                return total
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


__all__ = [
    "KIND_CONFIG",
    "KIND_CONFIG_SIDECAR",
    "KIND_DATA",
    "KIND_EXTRA",
    "KIND_STATE",
    "ScopeEntry",
    "ServiceRoots",
    "resolve_scope",
    "scope_bytes",
]
