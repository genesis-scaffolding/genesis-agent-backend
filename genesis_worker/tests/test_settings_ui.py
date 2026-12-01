"""Tests for the Settings page render flow (ADR-034).

The Settings page lives at ``genesis_worker/ui/settings.py`` and is run
by Streamlit's app shell which sets ``session_state['worker']`` before
handing control to the page. Tests below mock that fixture.

We use ``streamlit.testing.v1.AppTest`` to render the page; the worker
is wired via a real ``GenesisWorker`` against a tmp state_dir so the
page's calls into the facade hit the actual code paths (file IO,
snapshots, refresh).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from genesis_worker import GenesisWorker
from genesis_worker.settings import PathsSettings, Settings


def _make_worker(tmp_path: Path) -> GenesisWorker:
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


_SETTINGS_PAGE = Path(__file__).parent.parent / "ui" / "settings.py"


def test_settings_page_renders_without_exception(tmp_path: Path) -> None:
    worker = _make_worker(tmp_path)
    at = AppTest.from_file(str(_SETTINGS_PAGE), default_timeout=30)
    at.session_state["worker"] = worker
    at.run()
    assert not at.exception, f"page crashed: {at.exception}"


def test_settings_page_lists_path_knobs(tmp_path: Path) -> None:
    worker = _make_worker(tmp_path)
    at = AppTest.from_file(str(_SETTINGS_PAGE), default_timeout=30)
    at.session_state["worker"] = worker
    at.run()
    body = "\n".join(str(m.value) for m in at.markdown)
    # Effective settings table renders each knob's env-key form.
    assert "GENESIS_PATHS__VAULT_PATH" in body
    assert "GENESIS_PATHS__DATA_DIR" in body
    assert "GENESIS_SOURCES__HUGGINGFACE__LOCAL_PATH" in body
    # Per-service knobs deliberately absent:
    assert "GENESIS_SERVICES__LLAMA_SWAP__LISTEN_ADDR" not in body


def test_settings_save_calls_refresh_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving the form calls ``worker.refresh_config()``.

    Verifies the page wires to the facade correctly without exercising
    Streamlit's click event (which AppTest handles opaquely). We patch
    the facade methods to record calls.
    """
    worker = _make_worker(tmp_path)
    refresh_calls: list[int] = []
    write_calls: list[dict] = []
    monkeypatch.setattr(
        worker, "write_user_overrides", lambda values: write_calls.append(dict(values))
    )
    monkeypatch.setattr(
        worker,
        "refresh_config",
        lambda: (refresh_calls.append(1), worker._catalog_cache.__setattr__("_v", None))[0],
    )
    monkeypatch.setattr(
        worker,
        "read_user_overrides",
        lambda: {"GENESIS_PATHS__VAULT_PATH": "/srv/vault"},
    )

    at = AppTest.from_file(str(_SETTINGS_PAGE), default_timeout=30)
    at.session_state["worker"] = worker
    at.run()
    assert not at.exception

    # Click each "Override" checkbox to enable editing, then click save.
    for checkbox in at.checkbox:
        checkbox.check()
    at.run()
    button = at.button(key="settings-save-overrides")
    assert button is not None
    button.click()
    at.run()

    assert refresh_calls, "refresh_config was not called after save"
    assert write_calls, "write_user_overrides was not called after save"


@pytest.mark.parametrize(
    "env_key,field_name",
    [
        ("GENESIS_PATHS__VAULT_PATH", "vault_path"),
        ("GENESIS_PATHS__MEDIA_VAULT_PATH", "media_vault_path"),
        ("GENESIS_PATHS__DATA_DIR", "data_dir"),
        ("GENESIS_PATHS__CONFIG_DIR", "config_dir"),
        ("GENESIS_PATHS__CACHE_DIR", "cache_dir"),
        ("GENESIS_PATHS__STATE_DIR", "state_dir"),
        ("GENESIS_PATHS__LOG_DIR", "log_dir"),
    ],
)
def test_each_path_knob_renders_in_effective_table(
    tmp_path: Path, env_key: str, field_name: str
) -> None:
    worker = _make_worker(tmp_path)
    snapshots = worker.snapshot_settings()
    assert any(s.name == f"paths.{field_name}" for s in snapshots), (
        f"snapshot missing path knob {field_name}"
    )
    assert any(s.override_key == env_key for s in snapshots), f"snapshot missing env key {env_key}"


# --- the Backup section (ADR-050) --------------------------------------------


def test_the_settings_page_carries_the_backup_section(tmp_path: Path) -> None:
    """The Backup section is part of the Settings page, not a nav entry."""
    worker = _make_worker(tmp_path)
    at = AppTest.from_file(str(_SETTINGS_PAGE), default_timeout=30)
    at.session_state["worker"] = worker
    at.run()
    assert not at.exception, f"page crashed: {at.exception}"
    headers = [str(h.value) for h in at.header]
    assert "Backup" in headers


def test_the_backup_knobs_ride_the_override_layer(tmp_path: Path) -> None:
    """The scalars are ordinary override knobs — the editor covers them."""
    worker = _make_worker(tmp_path)
    snapshots = worker.snapshot_settings()
    by_key = {s.override_key: s for s in snapshots}
    assert by_key["GENESIS_BACKUP__KEEP"].value == 7
    assert by_key["GENESIS_BACKUP__RESTART_BATCH"].value == 2
    assert by_key["GENESIS_BACKUP__STOP_TIMEOUT_S"].value == 30
    assert by_key["GENESIS_PATHS__BACKUP_PATH"].value == tmp_path / "data" / "backups"


# --- extra overrides (the sorted-dict unpacking regression) -----------------


def _extras() -> dict[str, str]:
    """Extra override keys, all longer than two characters.

    The regressed ``_format_existing_extras`` unpacked ``sorted(dict)`` —
    which yields the *keys* — as ``k, v`` pairs. That only worked for
    exactly-two-character keys, so any realistic key crashed the page.
    """
    return {
        "GENESIS_SERVICES__METUBE__LISTEN_PORT": "18000",
        "GENESIS_SERVICES__GENESIS_PRODUCTIVITY__API_PORT": "18001",
        "SOME_OTHER_KEY": "value",
    }


def test_settings_page_renders_extra_overrides_with_long_keys(tmp_path: Path) -> None:
    """Extra override keys longer than two characters must not crash the page."""
    worker = _make_worker(tmp_path)
    worker.write_user_overrides(_extras())

    at = AppTest.from_file(str(_SETTINGS_PAGE), default_timeout=30)
    at.session_state["worker"] = worker
    at.run()
    assert not at.exception, f"page crashed: {at.exception}"

    rendered = at.text_area(key="settings-extra-overrides")
    assert rendered is not None
    body = rendered.value or ""
    for key, value in _extras().items():
        assert f"{key}={value}" in body


def test_settings_page_save_preserves_extra_overrides_verbatim(tmp_path: Path) -> None:
    """The extras round-trip: rendered into the textarea, saved back unchanged."""
    worker = _make_worker(tmp_path)
    extras = _extras()
    worker.write_user_overrides(dict(extras))

    at = AppTest.from_file(str(_SETTINGS_PAGE), default_timeout=30)
    at.session_state["worker"] = worker
    at.run()
    assert not at.exception, f"page crashed: {at.exception}"

    button = at.button(key="settings-save-overrides")
    assert button is not None
    button.click()
    at.run()
    assert not at.exception, f"page crashed on save: {at.exception}"

    saved = worker.read_user_overrides()
    for key, value in extras.items():
        assert saved.get(key) == value, f"{key} was not preserved verbatim"
    # Nothing else was dropped or added: the file holds exactly the extras.
    assert saved == extras
