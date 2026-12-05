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
    tables = [frame.value for frame in at.dataframe if "Name" in frame.value]
    assert len(tables) == 1
    assert "backup-2026-11-23T14-30-00.tar.gz" in tables[0]["Name"].tolist()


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


def _archive_with_gaps(path: Path, gaps: list[str]) -> None:
    """A minimal archive whose manifest records the paths it could not read."""
    import io
    import json
    import tarfile

    manifest = {
        "schema_version": 2,
        "complete": False,
        "skipped": [{"path": gap, "source": gap, "reason": "permission denied"} for gap in gaps],
        "scope": [],
        "files": [],
    }
    raw = json.dumps(manifest).encode()
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))


def test_the_preflight_table_names_the_paths_the_worker_cannot_read(tmp_path: Path) -> None:
    """The ownership audit is on the page, with the command that fixes it."""
    worker = _worker(tmp_path)
    data_dir = worker.settings.paths.data_dir / "cptr"
    data_dir.mkdir(parents=True)
    data_dir.chmod(0o000)
    try:
        at = _render(worker)
    finally:
        data_dir.chmod(0o700)

    warnings = " ".join(str(w.value) for w in at.warning)
    assert "not the worker's to read" in warnings
    tables = [frame.value for frame in at.dataframe if "Path" in frame.value]
    assert tables, "the ownership table is missing"
    assert "data/cptr" in tables[0]["Path"].tolist()


def test_the_restore_confirmation_names_the_gaps_the_archive_records(tmp_path: Path) -> None:
    """An incomplete archive is restored behind an explicit acknowledgement."""
    worker = _worker(tmp_path)
    backup_dir = worker.backup_path()
    backup_dir.mkdir(parents=True, exist_ok=True)
    name = "backup-2026-11-23T14-30-00.tar.gz"
    _archive_with_gaps(backup_dir / name, ["data/immich/db"])

    at = _render(worker)
    at.button(key=f"backup-restore-{name}").click()
    at.run()

    errors = " ".join(str(e.value) for e in at.error)
    assert "data/immich/db" in errors
    labels = {str(c.label) for c in at.checkbox}
    assert "I understand this archive is missing part of the data" in labels


def test_an_incomplete_last_run_is_called_out(tmp_path: Path) -> None:
    """The status block says the last archive was not whole."""
    from genesis_worker.utils.models import BackupReport
    from genesis_worker.utils.state.backups import BackupState, write_backup_state

    worker = _worker(tmp_path)
    report = BackupReport(
        kind="backup",
        ok=True,
        started_at="2026-11-23T14:30:00+00:00",
        finished_at="2026-11-23T14:31:00+00:00",
        message="3 file(s) archived",
        complete=False,
        skipped_paths=("data/immich/db",),
    )
    write_backup_state(
        worker.settings.paths.state_dir,
        BackupState(last_report=report.to_dict()),
    )

    at = _render(worker)
    warnings = " ".join(str(w.value) for w in at.warning)
    assert "incomplete" in warnings
    assert "data/immich/db" in warnings


def test_a_restore_report_that_could_not_carry_over_says_so(tmp_path: Path) -> None:
    """A restore's gaps are not an incomplete archive — the wording must say so.

    A restore's ``skipped_paths`` are the excluded paths that could not
    be carried over from the pre-restore copy — the installed binaries,
    the cache. Calling that "an incomplete archive" is wrong.
    """
    from genesis_worker.utils.models import BackupReport
    from genesis_worker.utils.state.backups import BackupState, write_backup_state

    worker = _worker(tmp_path)
    report = BackupReport(
        kind="restore",
        ok=True,
        started_at="2026-11-23T14:30:00+00:00",
        finished_at="2026-11-23T14:31:00+00:00",
        message="restored 1 entry",
        complete=False,
        skipped_paths=("data/immich/installs",),
        skipped_count=1,
    )
    write_backup_state(
        worker.settings.paths.state_dir,
        BackupState(last_report=report.to_dict()),
    )

    at = _render(worker)
    warnings = " ".join(str(w.value) for w in at.warning)
    assert "could not carry over 1 excluded path(s)" in warnings
    assert "data/immich/installs" in warnings
    assert "the last archive is incomplete" not in warnings
    # No copy was kept — the panel must not claim that one was.
    assert "the pre-restore copy was removed" in warnings
    assert "was kept at" not in warnings


def test_a_restore_that_kept_its_copy_says_where(tmp_path: Path) -> None:
    """The kept copy is named — the panel does not assert it blindly."""
    from genesis_worker.utils.models import BackupReport
    from genesis_worker.utils.state.backups import BackupState, write_backup_state

    worker = _worker(tmp_path)
    report = BackupReport(
        kind="restore",
        ok=False,
        started_at="2026-11-23T14:30:00+00:00",
        finished_at="2026-11-23T14:31:00+00:00",
        message="restored 1 entry",
        complete=False,
        skipped_paths=("data/immich/installs",),
        skipped_count=1,
        kept_copies=("/data/immich.restore-backup-2026-11-23T14-31-00",),
    )
    write_backup_state(
        worker.settings.paths.state_dir,
        BackupState(last_report=report.to_dict()),
    )

    at = _render(worker)
    warnings = " ".join(str(w.value) for w in at.warning)
    assert "could not carry over 1 excluded path(s)" in warnings
    assert "the pre-restore copy was kept at" in warnings
    assert "data/immich.restore-backup-2026-11-23T14-31-00" in warnings


def test_a_restore_of_an_incomplete_archive_says_so(tmp_path: Path) -> None:
    """The archive's own gaps are what the operator must know.

    Restoring an archive that recorded gaps over a readable live tree
    fails nothing: nothing was left to carry over, and no copy was
    kept. The warning must say that the archive was incomplete — and
    must not claim anything about a carry-over or a kept copy.
    """
    from genesis_worker.utils.models import BackupReport
    from genesis_worker.utils.state.backups import BackupState, write_backup_state

    worker = _worker(tmp_path)
    report = BackupReport(
        kind="restore",
        ok=True,
        started_at="2026-11-23T14:30:00+00:00",
        finished_at="2026-11-23T14:31:00+00:00",
        message="restored 1 entry",
        complete=False,
        skipped_paths=(),
        skipped_count=0,
        archive_skipped_paths=("data/immich/db",),
        archive_skipped_count=1,
    )
    write_backup_state(
        worker.settings.paths.state_dir,
        BackupState(last_report=report.to_dict()),
    )

    at = _render(worker)
    warnings = " ".join(str(w.value) for w in at.warning)
    assert "incomplete archive" in warnings
    assert "1 path(s) were never archived" in warnings
    assert "data/immich/db" in warnings
    # Nothing failed to carry over, and no copy was kept.
    assert "could not carry over" not in warnings
    assert "pre-restore copy" not in warnings
