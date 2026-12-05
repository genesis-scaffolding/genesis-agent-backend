"""The Backup section of the Settings page (ADR-050).

One section, five blocks: the status, the live progress of an in-flight
run, the ownership preflight, the settings, and the actions (back up
now, download, restore, restore from a file).

The scalar knobs (``keep``, ``restart_batch``, the grace timeout, the
archive location) are stored in the override file — the same store the
Settings page's "Save overrides" button writes — so a hand-edited
``GENESIS_BACKUP__KEEP=14`` and this form are the same knob. The
list-shaped knobs (which services, which extra paths, which excludes)
live in the node-level JSON sidecar.

A backup stops every running service while the archive is built, and a
restore replaces live data: both actions are behind an explicit
confirmation that names what is affected.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from genesis_worker.ui._render import format_bytes
from genesis_worker.utils.backups.scope import scope_bytes
from genesis_worker.utils.backups.settings import DEFAULT_EXCLUDE_GLOBS

_OVERRIDE_KEYS = {
    "keep": "GENESIS_BACKUP__KEEP",
    "restart_batch": "GENESIS_BACKUP__RESTART_BATCH",
    "stop_timeout_s": "GENESIS_BACKUP__STOP_TIMEOUT_S",
    "backup_path": "GENESIS_PATHS__BACKUP_PATH",
}


def _running_names(worker: Any) -> list[str]:
    """The display names of the services that are running right now."""
    out: list[str] = []
    for info in worker.list_enabled_services():
        if worker.service(info.name).is_running():
            out.append(info.display_name)
    return out


def _render_status(worker: Any) -> dict[str, Any]:
    status = worker.backup_status()
    archives = status.get("archives") or []
    settings = status.get("settings") or {}
    last = status.get("last_report")

    cols = st.columns(3)
    cols[0].metric("Archives kept", len(archives))
    cols[1].metric("Rotate after", settings.get("keep", 7))
    cols[2].metric("Restart batch", settings.get("restart_batch", 2))

    if last:
        outcome = "ok" if last.get("ok") else "failed"
        st.caption(
            f"Last run ({last.get('kind', '?')}): {outcome} — "
            f"{last.get('message', '')} at {last.get('finished_at', '')}"
        )
        if last.get("kept_copies"):
            st.warning(
                "The last restore kept its pre-restore copies: "
                + ", ".join(str(p) for p in last["kept_copies"])
            )
        if last.get("complete") is False:
            skipped = [str(p) for p in last.get("skipped_paths") or []]
            count = int(last.get("skipped_count") or len(skipped))
            archive_gaps = [str(p) for p in last.get("archive_skipped_paths") or []]
            archive_count = int(last.get("archive_skipped_count") or len(archive_gaps))
            if last.get("kind") == "restore":
                if skipped:
                    kept = [str(p) for p in last.get("kept_copies") or []]
                    kept_note = (
                        "the pre-restore copy was kept at " + ", ".join(kept)
                        if kept
                        else "the pre-restore copy was removed"
                    )
                    st.warning(
                        f"The last restore could not carry over {count} excluded path(s) — "
                        f"{kept_note}, and the excluded paths (the installed binaries, the "
                        "cache) are not in the restored tree: " + ", ".join(skipped[:20])
                    )
                else:
                    st.warning(
                        f"The last restore used an incomplete archive — {archive_count} "
                        "path(s) were never archived and did not come back: "
                        + ", ".join(archive_gaps[:20])
                    )
            else:
                st.warning(
                    f"The last archive is incomplete — {count} path(s) could not be "
                    "read and were not archived: " + ", ".join(skipped[:20])
                )
    else:
        st.caption("No backup has run yet.")

    if not archives:
        st.caption("No archives stored yet.")
        return status
    rows = [
        {
            "Name": a.get("name", ""),
            "Size": format_bytes(int(a.get("size_bytes", 0))),
            "Created": a.get("created_at", ""),
            "Verified": "yes" if a.get("verified") else "no",
        }
        for a in archives
    ]
    st.dataframe(rows, hide_index=True, width="stretch")
    return status


def _render_preflight(status: dict[str, Any]) -> None:
    """The ownership audit: which paths the worker cannot read, and the fix."""
    findings = status.get("preflight") or []
    existing = [f for f in findings if f.get("exists")]
    if not existing:
        return
    st.subheader("Ownership preflight")
    problems = [f for f in existing if f.get("reason")]
    if problems:
        st.warning(
            f"{len(problems)} path(s) in the backup scope are not the worker's to read. "
            "They will not be archived — the archive says so when it is built."
        )
        for finding in problems[:10]:
            st.code(str(finding.get("remediation", "")), language=None)
    rows = [
        {
            "Path": str(finding.get("archive_path", "")),
            "Owner": str(finding.get("owner_name", "")),
            "Mode": str(finding.get("mode", "")),
            "Readable": "yes" if finding.get("readable") else "no",
            "Writable": "yes" if finding.get("writable") else "no",
            "Note": str(finding.get("reason", "")),
        }
        for finding in existing
    ]
    st.dataframe(rows, hide_index=True, width="stretch")


def _render_progress(worker: Any) -> None:
    jobs = worker.backup_jobs.in_flight()
    if not jobs:
        return
    job = jobs[0]

    @st.fragment(run_every="5s")
    def _progress(job_id: str = job.id) -> None:
        current = worker.backup_job(job_id)
        if current is None:
            return
        st.markdown(f"**{current.kind} in progress** — {current.phase}")
        if current.log:
            st.code("\n".join(current.log[-20:]))
        if current.state != "running":
            st.rerun(scope="app")

    _progress()


def _render_settings(worker: Any) -> None:
    settings = worker.backup_settings()
    services = sorted(info.name for info in worker.list_enabled_services())
    include = list(settings.scope.services_include)
    exclude = list(settings.scope.services_exclude)
    include_paths = "\n".join(settings.scope.include_paths)
    # The sidecar holds the operator's own patterns; the built-ins are
    # always applied on top of them.
    raw = worker.read_backup_settings()
    operator_globs = raw.get("exclude_globs") or []
    exclude_globs = "\n".join(str(pattern) for pattern in operator_globs)
    paths = worker.settings.paths

    with st.form("backup-settings"):
        st.text_input(
            "Archive location",
            value=str(paths.backup_path or paths.resolved_backup_path),
            key="backup-path",
        )
        st.number_input(
            "Archives to keep",
            min_value=1,
            value=int(settings.keep),
            step=1,
            key="backup-keep",
        )
        st.number_input(
            "Services restarted at a time",
            min_value=1,
            value=int(settings.restart_batch),
            step=1,
            key="backup-restart-batch",
        )
        st.number_input(
            "Grace period per stop (seconds)",
            min_value=0,
            value=int(settings.stop_timeout_s),
            step=1,
            key="backup-stop-timeout",
        )
        st.multiselect(
            "Services to include (empty = every enabled service)",
            options=services,
            default=[s for s in include if s in services],
            key="backup-include",
        )
        st.multiselect(
            "Services to exclude",
            options=services,
            default=[s for s in exclude if s in services],
            key="backup-exclude",
        )
        st.text_area(
            "Extra paths to include (one absolute path per line)",
            value=include_paths,
            key="backup-include-paths",
            height=80,
        )
        st.text_area(
            "Paths to exclude (one glob per line — added to the built-ins)",
            value=exclude_globs,
            key="backup-exclude-globs",
            height=80,
        )
        st.caption(
            "The built-in excludes always apply: "
            + ", ".join(DEFAULT_EXCLUDE_GLOBS)
            + ". Your patterns are added to them."
        )
        st.checkbox(
            "Include the model and media vaults",
            value=bool(settings.scope.include_vaults),
            key="backup-include-vaults",
        )
        submitted = st.form_submit_button("Save backup settings", type="primary")

    if not submitted:
        return

    overrides = dict(worker.read_user_overrides())
    overrides[_OVERRIDE_KEYS["keep"]] = str(st.session_state["backup-keep"])
    overrides[_OVERRIDE_KEYS["restart_batch"]] = str(st.session_state["backup-restart-batch"])
    overrides[_OVERRIDE_KEYS["stop_timeout_s"]] = str(st.session_state["backup-stop-timeout"])
    # An empty archive location means "the default" — writing an empty
    # value would coerce to ``Path(".")`` and drop the archives into the
    # worker's working directory.
    archive_path = str(st.session_state["backup-path"]).strip()
    if archive_path:
        overrides[_OVERRIDE_KEYS["backup_path"]] = archive_path
    else:
        overrides.pop(_OVERRIDE_KEYS["backup_path"], None)

    sidecar = {
        "services": {
            "include": list(st.session_state["backup-include"]),
            "exclude": list(st.session_state["backup-exclude"]),
        },
        "include_paths": [
            line.strip()
            for line in str(st.session_state["backup-include-paths"]).splitlines()
            if line.strip()
        ],
        "exclude_globs": [
            line.strip()
            for line in str(st.session_state["backup-exclude-globs"]).splitlines()
            if line.strip()
        ],
        "include_vaults": bool(st.session_state["backup-include-vaults"]),
    }

    try:
        worker.write_user_overrides(overrides)
        worker.write_backup_settings(sidecar)
        worker.refresh_config()
    except Exception as exc:  # noqa: BLE001 — surface inline
        st.error(f"The backup settings could not be saved: {exc}")
        return
    st.success("Backup settings saved.")
    st.rerun()


def _render_actions(worker: Any) -> None:
    running = _running_names(worker)
    settings = worker.backup_settings()
    scope = worker.backup_scope()
    estimate = scope_bytes(scope)

    st.subheader("Back up now")
    if running:
        st.warning(
            "A backup stops every running service while the archive is built: "
            + ", ".join(running)
            + ". The services are restarted in batches afterwards."
        )
    else:
        st.info("No service is running — a backup will not interrupt anything.")
    st.caption(f"Scope: {len(scope)} entries, roughly {format_bytes(estimate)} before compression.")
    with_vaults = st.checkbox(
        "Include the model and media vaults in this run",
        value=bool(settings.scope.include_vaults),
        key="backup-run-include-vaults",
    )
    if with_vaults:
        st.warning(
            "The model and media vaults are included in this archive. They are "
            "large, and restoring such an archive replaces the vaults' content "
            "as well as the services'."
        )
    confirmed = st.checkbox("I understand the services will be stopped", key="backup-confirm-run")
    if confirmed and st.button("Back up now", key="backup-start", type="primary"):
        try:
            job_id = worker.start_backup(include_vaults=with_vaults)
        except Exception as exc:  # noqa: BLE001 — surface inline
            st.error(f"The backup could not be started: {exc}")
        else:
            st.success(f"Backup started — job {job_id}.")
            st.rerun()

    st.divider()
    st.subheader("Restore")
    st.warning(
        "A restore replaces the node's live service data with the archive's. "
        "The replaced data is kept until the services come back up."
    )
    st.caption(
        "What the archive excluded — the installed binaries, the cache, the "
        "logs — is carried over from the live tree, so a service never loses "
        "its binary."
    )
    archives = worker.backup_status().get("archives") or []
    for archive in archives:
        name = str(archive.get("name", ""))
        cols = st.columns([4, 1, 1])
        cols[0].markdown(f"`{name}`")
        with cols[1]:
            st.download_button(
                "Download",
                data=_archive_bytes(worker, name),
                file_name=name,
                mime="application/gzip",
                key=f"backup-download-{name}",
            )
        with cols[2]:
            if st.button("Restore", key=f"backup-restore-{name}"):
                st.session_state[f"backup-restore-confirm-{name}"] = True
        if st.session_state.get(f"backup-restore-confirm-{name}"):
            st.error(
                f"Restoring {name} replaces the live data of "
                f"{int(archive.get('size_bytes', 0))} bytes worth of archive. "
                "The services are stopped, the data is swapped, and they are "
                "restarted in batches."
            )
            gaps = worker.backup_archive_gaps(name)
            acknowledged = True
            if gaps:
                st.error(
                    f"This archive is incomplete — {len(gaps)} path(s) were never "
                    "archived and will not come back: " + ", ".join(gaps[:20])
                )
                acknowledged = bool(
                    st.checkbox(
                        "I understand this archive is missing part of the data",
                        key=f"backup-restore-gaps-{name}",
                    )
                )
            allow_other_host = st.checkbox(
                "Allow an archive taken on another node",
                key=f"backup-restore-other-host-{name}",
            )
            if st.button("Yes, restore this archive", key=f"backup-restore-yes-{name}"):
                if not acknowledged:
                    st.error("The restore needs the acknowledgement: the archive is incomplete.")
                else:
                    try:
                        job_id = worker.start_restore(
                            name, confirm=True, allow_host_mismatch=allow_other_host
                        )
                    except Exception as exc:  # noqa: BLE001 — surface inline
                        st.error(f"The restore could not be started: {exc}")
                    else:
                        st.success(f"Restore started — job {job_id}.")
                        st.rerun()

    st.divider()
    st.subheader("Restore from a file")
    uploaded = st.file_uploader("Archive file", type=["gz"], key="backup-upload")
    pending = st.session_state.get("backup-upload-name")
    if (
        pending is None
        and uploaded is not None
        and st.button("Restore the uploaded archive", key="backup-restore-upload")
    ):
        try:
            name = worker.save_uploaded_archive(
                uploaded.getvalue(), uploaded.name or "uploaded.tar.gz"
            )
        except Exception as exc:  # noqa: BLE001 — surface inline
            st.error(f"The archive could not be stored: {exc}")
        else:
            st.session_state["backup-upload-name"] = name
            st.session_state["backup-upload-gaps"] = worker.backup_archive_gaps(name)
            st.rerun()
    if pending:
        gaps = [str(gap) for gap in st.session_state.get("backup-upload-gaps") or []]
        acknowledged = True
        if gaps:
            st.error(
                f"This archive is incomplete — {len(gaps)} path(s) were never "
                "archived and will not come back: " + ", ".join(gaps[:20])
            )
            acknowledged = bool(
                st.checkbox(
                    "I understand this archive is missing part of the data",
                    key="backup-upload-gaps-ack",
                )
            )
        if st.button("Yes, restore the uploaded archive", key="backup-restore-upload-yes"):
            if not acknowledged:
                st.error("The restore needs the acknowledgement: the archive is incomplete.")
            else:
                try:
                    job_id = worker.start_restore(str(pending), confirm=True)
                except Exception as exc:  # noqa: BLE001 — surface inline
                    st.error(f"The restore could not be started: {exc}")
                else:
                    st.session_state.pop("backup-upload-name", None)
                    st.session_state.pop("backup-upload-gaps", None)
                    st.success(f"Restore started — job {job_id}.")
                    st.rerun()


def _archive_bytes(worker: Any, name: str) -> bytes:
    try:
        return worker.backup_archive_path(name).read_bytes()
    except (OSError, ValueError):
        return b""


def render_backup_panel(worker: Any) -> None:
    """Render the whole Backup section.

    A broken backup settings file must not take the Settings page with
    it: the reads are guarded and the failure is shown inline.
    """
    with st.container(border=True):
        st.header("Backup")
        st.caption(
            "One archive per run holds the node's service data, configuration "
            "and state. Every service is stopped while it is built. The "
            "archives hold secrets — a downloaded archive is a credential."
        )
        try:
            status = _render_status(worker)
            _render_progress(worker)
        except (OSError, TypeError, ValueError) as exc:
            st.error(
                f"The backup status could not be read: {exc}. "
                "The backup settings file is probably malformed — fix it and reload."
            )
            return
        st.divider()
        try:
            _render_preflight(status)
        except (OSError, TypeError, ValueError) as exc:
            st.error(f"The ownership preflight could not be read: {exc}")
        st.divider()
        try:
            _render_settings(worker)
        except (OSError, TypeError, ValueError) as exc:
            st.error(f"The backup settings could not be read: {exc}")
            return
        st.divider()
        try:
            _render_actions(worker)
        except (OSError, TypeError, ValueError) as exc:
            st.error(f"The backup actions could not be prepared: {exc}")


__all__ = ["DEFAULT_EXCLUDE_GLOBS", "render_backup_panel"]
