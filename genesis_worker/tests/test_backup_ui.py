"""The Backup section of the Settings page (ADR-050).

Rendered through Streamlit's ``AppTest`` against the real Settings page
— the section is part of that page, not a nav entry of its own.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from genesis_worker import GenesisWorker
from genesis_worker.settings import PathsSettings, Settings
from genesis_worker.utils.backups.job import write_job
from genesis_worker.utils.models import BackupJobView

_SETTINGS_PAGE = Path(__file__).parent.parent / "ui" / "settings.py"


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


def _render(worker: GenesisWorker) -> AppTest:
    at = AppTest.from_file(str(_SETTINGS_PAGE), default_timeout=30)
    at.session_state["worker"] = worker
    at.run()
    assert not at.exception, f"page crashed: {at.exception}"
    return at


def test_the_backup_section_renders(tmp_path: Path) -> None:
    at = _render(_worker(tmp_path))
    headers = [str(h.value) for h in at.header]
    assert "Backup" in headers


def test_the_status_block_shows_the_archive_count(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    at = _render(worker)
    metrics = {str(m.label): str(m.value) for m in at.metric}
    assert metrics.get("Archives kept") == "0"
    assert metrics.get("Rotate after") == "7"
    assert metrics.get("Restart batch") == "2"


def test_the_archive_table_lists_the_stored_archives(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    backup_dir = worker.backup_path()
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / "backup-2026-11-23T14-30-00.tar.gz").write_bytes(b"payload")

    at = _render(worker)
    assert len(at.dataframe) == 1
    rows = at.dataframe[0].value
    assert "backup-2026-11-23T14-30-00.tar.gz" in rows["Name"].tolist()


def test_the_backup_warning_names_the_services_that_will_be_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(tmp_path)
    monkeypatch.setattr(worker.service("cptr"), "is_running", lambda: True)

    at = _render(worker)
    warnings = " ".join(str(w.value) for w in at.warning)
    assert "stops every running service" in warnings
    assert "Open WebUI Computer" in warnings


def test_a_backup_without_a_running_service_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = _worker(tmp_path)
    monkeypatch.setattr(worker.service("cptr"), "is_running", lambda: False)

    at = _render(worker)
    body = " ".join(str(i.value) for i in at.info)
    assert "No service is running" in body


def test_the_restore_is_behind_a_serious_warning(tmp_path: Path) -> None:
    worker = _worker(tmp_path)
    backup_dir = worker.backup_path()
    backup_dir.mkdir(parents=True, exist_ok=True)
    (backup_dir / "backup-2026-11-23T14-30-00.tar.gz").write_bytes(b"payload")

    at = _render(worker)
    warnings = " ".join(str(w.value) for w in at.warning)
    assert "replaces the node's live service data" in warnings
    # The restore button exists, but the confirmation is a second step.
    assert any(str(b.label) == "Restore" for b in at.button)


def test_the_settings_form_carries_the_knobs(tmp_path: Path) -> None:
    at = _render(_worker(tmp_path))
    labels = {str(n.label) for n in at.number_input}
    assert "Archives to keep" in labels
    assert "Services restarted at a time" in labels
    assert "Grace period per stop (seconds)" in labels
    assert any(str(t.label) == "Archive location" for t in at.text_input)


def test_the_backup_needs_a_confirmation_before_it_starts(tmp_path: Path) -> None:
    at = _render(_worker(tmp_path))
    labels = {str(c.label) for c in at.checkbox}
    assert "I understand the services will be stopped" in labels


def test_an_in_flight_job_shows_the_progress_block(tmp_path: Path) -> None:

    worker = _worker(tmp_path)
    write_job(
        worker.settings.paths.state_dir,
        BackupJobView(
            id="inflight",
            kind="backup",
            state="running",
            phase="building the archive",
            created_at="2026-11-23T14:30:00+00:00",
            updated_at="2026-11-23T14:30:00+00:00",
            pid=os.getpid(),
            log=("stopping services",),
        ),
    )
    at = _render(worker)
    body = " ".join(str(m.value) for m in at.markdown)
    assert "in progress" in body


def test_a_corrupt_settings_file_does_not_take_the_page_down(tmp_path: Path) -> None:
    """A broken scope definition must not break the Settings page."""
    from genesis_worker.utils.config_overrides import backup_settings_path

    worker = _worker(tmp_path)
    path = backup_settings_path(tmp_path / "config")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[1, 2, 3]")

    at = _render(worker)
    assert not at.exception, f"page crashed: {at.exception}"
    errors = " ".join(str(e.value) for e in at.error)
    assert "backup settings" in errors
    # The rest of the page is still there.
    assert "Effective settings" in " ".join(str(h.value) for h in at.header)


def test_the_archive_location_can_be_cleared(tmp_path: Path) -> None:
    """An empty location must not coerce to the worker's working directory."""
    from genesis_worker.utils.config_overrides import backup_settings_path

    worker = _worker(tmp_path)
    path = backup_settings_path(tmp_path / "config")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")

    at = _render(worker)
    location = at.text_input(key="backup-path")
    assert location is not None
    location.set_value("")
    at.run()

    assert worker.backup_path() == tmp_path / "data" / "backups"
