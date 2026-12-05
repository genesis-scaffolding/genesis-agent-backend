"""The effective backup settings (ADR-050).

Two stores, one resolved view:

- the **scalars** (``keep``, ``restart_batch``, ``stop_timeout_s``)
  ride the env / override layer — ``GENESIS_BACKUP__KEEP`` and
  friends — so the Settings page's existing "Save overrides" button
  covers them with no new machinery;
- the **lists** (which services, which extra paths, which excludes,
  the vault opt-in) live in the node-level JSON sidecar at
  ``<config_dir>/backup.json``, because ``KEY=VALUE`` cannot carry a
  list.

The sidecar wins for the lists it carries; the defaults below apply
when it is silent.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# The built-in excludes. ``installs/`` holds the installed binaries
# (reinstallable, and restoring them would roll a service back to an
# old build); ``cache/`` and ``*.log`` are disposable; ``ml-cache/`` is
# the container's own model cache (re-downloadable, and gigabytes of
# it). The built-ins are always applied — the operator's list is added
# to them, never a replacement.
DEFAULT_EXCLUDE_GLOBS: tuple[str, ...] = (
    "**/installs/**",
    "**/cache/**",
    "**/*.log",
    "**/ml-cache/**",
)

DEFAULT_KEEP = 7
DEFAULT_RESTART_BATCH = 2
DEFAULT_STOP_TIMEOUT_S = 30


@dataclass(frozen=True)
class BackupScopeSettings:
    """The list-shaped knobs — what the scope is narrowed by."""

    services_include: tuple[str, ...] = ()
    services_exclude: tuple[str, ...] = ()
    include_paths: tuple[str, ...] = ()
    exclude_globs: tuple[str, ...] = DEFAULT_EXCLUDE_GLOBS
    include_vaults: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "services": {
                "include": list(self.services_include),
                "exclude": list(self.services_exclude),
            },
            "include_paths": list(self.include_paths),
            "exclude_globs": list(self.exclude_globs),
            "include_vaults": self.include_vaults,
        }


@dataclass(frozen=True)
class EffectiveBackupSettings:
    """Every knob one backup run reads."""

    keep: int = DEFAULT_KEEP
    restart_batch: int = DEFAULT_RESTART_BATCH
    stop_timeout_s: int = DEFAULT_STOP_TIMEOUT_S
    scope: BackupScopeSettings = BackupScopeSettings()

    def to_dict(self) -> dict[str, Any]:
        return {
            "keep": self.keep,
            "restart_batch": self.restart_batch,
            "stop_timeout_s": self.stop_timeout_s,
            **self.scope.to_dict(),
        }


def _string_list(raw: Any, label: str) -> tuple[str, ...]:
    """A list of strings from the sidecar, or a loud failure."""
    if raw is None:
        return ()
    if isinstance(raw, str) or not isinstance(raw, Sequence):
        raise TypeError(f"malformed backup settings: {label} must be a list, got {raw!r}")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise TypeError(f"malformed backup settings: {label} must hold strings, got {item!r}")
        if item.strip():
            out.append(item.strip())
    return tuple(out)


def _merged_globs(raw: Any) -> tuple[str, ...]:
    """The built-in excludes plus the operator's, in that order.

    The operator's list is additive: a scope definition that silently
    degrades is the one thing this mechanism refuses (ADR-050 §2).
    """
    if raw is None:
        return DEFAULT_EXCLUDE_GLOBS
    out = list(DEFAULT_EXCLUDE_GLOBS)
    for pattern in _string_list(raw, "exclude_globs"):
        if pattern not in out:
            out.append(pattern)
    return tuple(out)


def parse_scope_settings(raw: Mapping[str, Any]) -> BackupScopeSettings:
    """Build the scope settings from the sidecar's payload.

    A malformed sidecar fails loudly: a scope definition that silently
    degrades would archive the wrong thing.
    """
    services = raw.get("services", {})
    if not isinstance(services, Mapping):
        raise TypeError(f"malformed backup settings: services must be an object, got {services!r}")
    exclude_globs = raw.get("exclude_globs")
    globs = _merged_globs(exclude_globs)
    include_vaults = raw.get("include_vaults", False)
    if not isinstance(include_vaults, bool):
        raise TypeError(
            f"malformed backup settings: include_vaults must be a boolean, got {include_vaults!r}"
        )
    return BackupScopeSettings(
        services_include=_string_list(services.get("include"), "services.include"),
        services_exclude=_string_list(services.get("exclude"), "services.exclude"),
        include_paths=_string_list(raw.get("include_paths"), "include_paths"),
        exclude_globs=globs,
        include_vaults=include_vaults,
    )


def resolve_backup_settings(
    *,
    keep: int = DEFAULT_KEEP,
    restart_batch: int = DEFAULT_RESTART_BATCH,
    stop_timeout_s: int = DEFAULT_STOP_TIMEOUT_S,
    sidecar: Mapping[str, Any] | None = None,
) -> EffectiveBackupSettings:
    """Merge the env layer's scalars with the sidecar's lists."""
    scope = parse_scope_settings(sidecar or {})
    return EffectiveBackupSettings(
        keep=max(1, int(keep)),
        restart_batch=max(1, int(restart_batch)),
        stop_timeout_s=max(0, int(stop_timeout_s)),
        scope=scope,
    )


__all__ = [
    "DEFAULT_EXCLUDE_GLOBS",
    "DEFAULT_KEEP",
    "DEFAULT_RESTART_BATCH",
    "DEFAULT_STOP_TIMEOUT_S",
    "BackupScopeSettings",
    "EffectiveBackupSettings",
    "parse_scope_settings",
    "resolve_backup_settings",
]
