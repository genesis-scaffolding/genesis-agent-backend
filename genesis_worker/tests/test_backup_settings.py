"""The effective backup settings (ADR-050).

The scalars ride the env / override layer; the lists live in the
node-level JSON sidecar. A corrupt sidecar must fail loudly — a scope
definition that silently degrades archives the wrong thing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from genesis_worker import GenesisWorker
from genesis_worker.settings import PathsSettings, Settings
from genesis_worker.utils.backups.settings import (
    DEFAULT_EXCLUDE_GLOBS,
    parse_scope_settings,
    resolve_backup_settings,
)
from genesis_worker.utils.config_overrides import (
    backup_settings_path,
    read_backup_settings,
    write_backup_settings,
)


def _worker(tmp_path: Path) -> GenesisWorker:
    settings = Settings(
        paths=PathsSettings(
            data_dir=tmp_path / "data",
            config_dir=tmp_path / "config",
            cache_dir=tmp_path / "cache",
            state_dir=tmp_path / "state",
            log_dir=tmp_path / "log",
        )
    )
    return GenesisWorker(settings=settings)


def test_defaults_match_the_adopted_values() -> None:
    settings = resolve_backup_settings()
    assert settings.keep == 7
    assert settings.restart_batch == 2
    assert settings.stop_timeout_s == 30
    assert settings.scope.exclude_globs == DEFAULT_EXCLUDE_GLOBS
    assert settings.scope.services_include == ()
    assert settings.scope.services_exclude == ()
    assert settings.scope.include_paths == ()
    assert settings.scope.include_vaults is False


def test_sidecar_round_trips_through_the_config_dir(tmp_path: Path) -> None:
    path = backup_settings_path(tmp_path / "config")
    values = {
        "services": {"include": ["vaultwarden"], "exclude": ["romm"]},
        "include_paths": ["/srv/extra"],
        "exclude_globs": ["**/tmp/**"],
        "include_vaults": True,
    }
    write_backup_settings(path, values)
    assert read_backup_settings(path) == values
    # The sidecar holds a scope definition, not a secret, but it lives
    # next to the secrets — the conservative mode is the default.
    assert path.stat().st_mode & 0o777 == 0o600


def test_missing_sidecar_reads_as_empty(tmp_path: Path) -> None:
    assert read_backup_settings(backup_settings_path(tmp_path / "config")) == {}


def test_corrupt_sidecar_fails_loudly(tmp_path: Path) -> None:
    path = backup_settings_path(tmp_path / "config")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    with pytest.raises(ValueError):
        read_backup_settings(path)


def test_malformed_sidecar_shape_fails_loudly() -> None:
    with pytest.raises(TypeError):
        parse_scope_settings({"services": "not-an-object"})
    with pytest.raises(TypeError):
        parse_scope_settings({"include_paths": "not-a-list"})
    with pytest.raises(TypeError):
        parse_scope_settings({"include_vaults": "yes-please"})


def test_env_overrides_and_the_sidecar_combine(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    worker.write_user_overrides(
        {
            "GENESIS_BACKUP__KEEP": "14",
            "GENESIS_BACKUP__RESTART_BATCH": "3",
            "GENESIS_BACKUP__STOP_TIMEOUT_S": "45",
        }
    )
    worker.refresh_config()
    worker.write_backup_settings(
        {
            "services": {"include": ["vaultwarden"]},
            "exclude_globs": ["**/tmp/**"],
        }
    )

    settings = worker.backup_settings()
    assert settings.keep == 14
    assert settings.restart_batch == 3
    assert settings.stop_timeout_s == 45
    assert settings.scope.services_include == ("vaultwarden",)
    # The operator's pattern is *added to* the built-ins — a scope
    # definition that silently degrades is what this refuses.
    assert "**/tmp/**" in settings.scope.exclude_globs
    for builtin in DEFAULT_EXCLUDE_GLOBS:
        assert builtin in settings.scope.exclude_globs


def test_scalar_knobs_round_trip_through_user_overrides(tmp_path: Path) -> None:
    """The scalars ride the existing override layer — no new machinery."""
    worker = _worker(tmp_path)
    worker.write_user_overrides({"GENESIS_BACKUP__KEEP": "14"})
    worker.refresh_config()

    assert worker.settings.backup.keep == 14
    assert worker.backup_settings().keep == 14
    # The override file is the store — the key is the env-var form.
    assert worker.read_user_overrides()["GENESIS_BACKUP__KEEP"] == "14"


def test_backup_path_setting_resolves_under_the_data_dir(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    assert worker.backup_path() == tmp_path / "data" / "backups"


def test_backup_path_override_moves_the_archive_directory(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    worker.write_user_overrides({"GENESIS_PATHS__BACKUP_PATH": str(tmp_path / "archives")})
    worker.refresh_config()
    assert worker.backup_path() == tmp_path / "archives"


def test_corrupt_sidecar_surfaces_from_the_facade(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    path = backup_settings_path(tmp_path / "config")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[1, 2, 3]")
    with pytest.raises(TypeError):
        worker.backup_settings()


def test_an_empty_archive_location_keeps_the_default(tmp_path: Path) -> None:
    """An empty override must not coerce to ``Path(".")`` — the cwd."""
    worker = _worker(tmp_path)
    worker.write_user_overrides({"GENESIS_PATHS__BACKUP_PATH": ""})
    worker.refresh_config()
    assert worker.backup_path() == tmp_path / "data" / "backups"


def test_the_archive_location_override_still_works(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    worker.write_user_overrides({"GENESIS_PATHS__BACKUP_PATH": str(tmp_path / "archives")})
    worker.refresh_config()
    assert worker.backup_path() == tmp_path / "archives"


def test_the_built_in_excludes_are_always_applied() -> None:
    """The operator's list is added to the built-ins, never a replacement.

    A scope definition that silently degrades is the one thing this
    mechanism refuses (ADR-050 §2).
    """
    assert "**/ml-cache/**" in DEFAULT_EXCLUDE_GLOBS
    settings = parse_scope_settings({"exclude_globs": ["**/tmp/**"]})
    assert "**/tmp/**" in settings.exclude_globs
    for builtin in DEFAULT_EXCLUDE_GLOBS:
        assert builtin in settings.exclude_globs


def test_the_sidecar_cannot_drop_a_built_in_exclude() -> None:
    """Even a sidecar that names the built-ins itself keeps them all."""
    settings = parse_scope_settings({"exclude_globs": ["**/cache/**"]})
    for builtin in DEFAULT_EXCLUDE_GLOBS:
        assert builtin in settings.exclude_globs
    # No duplicates.
    assert len(settings.exclude_globs) == len(set(settings.exclude_globs))


def test_the_sidecar_without_an_exclude_list_keeps_the_defaults() -> None:
    settings = parse_scope_settings({})
    assert settings.exclude_globs == DEFAULT_EXCLUDE_GLOBS
