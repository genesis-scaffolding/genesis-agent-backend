"""GenesisWorker — the single public facade for the worker package."""

from __future__ import annotations

import os
import shutil
import socket
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .catalog import CatalogService
from .contracts import (
    AcquireSession,
    AcquireStateKind,
    Catalog,
    InferenceService,
    InstallInProgressError,
    ModelSource,
    SecretsAccessor,
    ServiceCapabilityError,
)
from .registries import ServiceRegistry, SourceRegistry
from .utils.backups.job import BackupJobManager, JobContext
from .utils.backups.quiesce import ServiceHandle
from .utils.backups.runner import (
    REPORTED_SKIP_LIMIT,
    BackupRunRequest,
    RestoreRunRequest,
    run_backup,
    run_restore,
)
from .utils.backups.scope import ScopeEntry, ServiceRoots, resolve_scope
from .utils.backups.settings import EffectiveBackupSettings, resolve_backup_settings
from .utils.config_overrides import (
    backup_settings_path,
    read_backup_settings,
    read_user_overrides,
    write_backup_settings,
    write_user_overrides,
)
from .utils.models import BackupArchive, BackupJobView, ServiceInfo, SettingSnapshot, SourceInfo
from .utils.state.backups import (
    BackupArchiveRecord,
    BackupBusyError,
    BackupState,
    node_backup_lock,
    read_backup_state,
    write_backup_state,
)

if TYPE_CHECKING:
    from .settings import PathsSettings, Settings

# Keys that must not be set via user-overrides.env — secrets have their
# own access path (ADR-012). Stripping them silently would make a typo
# look like a successful write; refusing loudly is the right behaviour.
_FORBIDDEN_OVERRIDE_PREFIXES = ("GENESIS_SECRETS__",)

# The path fields that may be unset (an empty override value means
# "fall back to the default").
_OPTIONAL_PATH_FIELDS = ("vault_path", "media_vault_path", "backup_path")


_TERMINAL_KINDS = frozenset({"complete", "failed", "cancelled"})


class GenesisWorker:
    """Top-level facade for the worker."""

    def __init__(self, settings: Settings | None = None) -> None:
        # Owned by the facade. Tests / CLIs pass a pre-built Settings
        # for overrides; the default reads GENESIS_* env vars.
        self._settings = settings if settings is not None else _default_settings()

        # Auto-discovering registries — constructing each walks the
        # corresponding axis package and instantiates every concrete
        # implementation found. Adding a new source or service is one
        # new subpackage; no edits here.
        self._source_registry = SourceRegistry(self._settings)
        self._service_registry = ServiceRegistry(self._settings)

        # Catalog service uses the source registry; consumers can call
        # either ``worker.catalog_service.rescan()`` or the convenience
        # ``worker.rescan_catalog()``. The catalog is persisted at
        # ``state_dir/catalog.json`` so its ``generated_at`` is stable across
        # streamlit restarts when the vault hasn't changed (ADR-011).
        self._catalog_service = CatalogService(
            self._source_registry,
            catalog_path=self._settings.paths.state_dir / "catalog.json",
        )

        # Cached catalog. ``catalog()`` returns the most recent rescan;
        # ``rescan_catalog()`` always re-walks. The persisted file's
        # ``st_mtime_ns`` is tracked alongside so a rewrite by another
        # process (e.g. the UI's rescan) is picked up without a restart.
        self._catalog_cache: Catalog | None = None
        self._catalog_cache_mtime: int | None = None

        # Active acquire sessions, keyed by an opaque id. Pages and CLIs
        # call ``start_acquire`` and store the returned session object;
        # the facade also tracks them centrally so other surfaces (the
        # session_list page, the CLI) can list and cancel them.
        self._sessions: dict[str, tuple[str, AcquireSession]] = {}

        # Per-service install locks for ADR-038. Process-local — sufficient
        # under ADR-033's single-uvicorn-worker rule. ``install_service``
        # acquires non-blocking; a second caller gets
        # :class:`InstallInProgressError` immediately rather than queueing.
        self._install_locks: dict[str, threading.Lock] = {}

        # The backup job manager (ADR-050). The job's state lives on disk,
        # so a run started here is visible to the other worker process.
        self._backup_jobs = BackupJobManager(self._settings.paths.state_dir)

    # --- Settings -----------------------------------------------------------

    @property
    def settings(self) -> Settings:
        """The :class:`Settings` this worker was constructed with."""
        return self._settings

    # --- Registries (escape hatches) ---------------------------------------

    @property
    def sources(self) -> SourceRegistry:
        """The :class:`SourceRegistry` — escape hatch for advanced consumers."""
        return self._source_registry

    @property
    def services(self) -> ServiceRegistry:
        """The :class:`ServiceRegistry` — escape hatch for advanced consumers."""
        return self._service_registry

    @property
    def catalog_service(self) -> CatalogService:
        """The :class:`CatalogService` — escape hatch for advanced consumers."""
        return self._catalog_service

    @property
    def secrets(self) -> SecretsAccessor:
        """Framework-managed secrets accessor (ADR-012).

        Plugins read secrets via ``ctx.secrets.get(name)``; this method is
        for tests and CLIs that need direct access.
        """
        return self._settings.secrets.accessor()

    def secret(self, name: str) -> str | None:
        """Convenience: ``self.secrets.get(name)``."""
        return self._settings.secrets.accessor().get(name)

    # --- User overrides + refresh (ADR-034) -------------------------------

    def user_overrides_path(self) -> Path:
        """Path to the ``user-overrides.env`` file this worker reads."""
        from .settings import user_overrides_path

        return user_overrides_path(self._settings.paths)

    def read_user_overrides(self) -> dict[str, str]:
        """Current contents of the user-overrides file as a dict.

        Empty dict when the file is absent or has no parseable keys.
        """
        return read_user_overrides(self.user_overrides_path())

    def write_user_overrides(self, values: dict[str, str]) -> None:
        """Atomic write of the user-overrides file. Validates before writing.

        Refuses keys under ``GENESIS_SECRETS__*`` — those belong to the
        secrets access path (ADR-012), not the public override layer.
        """
        bad = [k for k in values if k.startswith(_FORBIDDEN_OVERRIDE_PREFIXES)]
        if bad:
            raise ValueError(
                f"cannot set secrets via user-overrides: {bad}; use the secrets access path instead"
            )
        write_user_overrides(self.user_overrides_path(), values)

    def refresh_service_options(self) -> None:
        """Re-resolve the flat service-option layer (ADR-057).

        ``Settings.services`` is a construction-time snapshot of the flat
        override layer: pydantic-settings reads the env chain once, when
        the object is built. The sidecar half of a service's options is
        read live, but the flat half is not — so a hand-edited
        ``GENESIS_SERVICES__*`` key is ignored until the worker restarts.

        This re-resolves the axis the way a fresh construction would and
        assigns it in place. Raises ``RuntimeError`` when the override
        file cannot be parsed — a broken file fails the action loudly
        rather than silently keeping the stale slice.
        """
        self._settings.refresh_service_options()

    def refresh_config(self) -> None:
        """Re-read user-overrides.env and rebuild internal state in place.

        Preserves the ``GenesisWorker`` object's identity — pages and
        routes that hold a reference continue to see the same facade.
        The catalog cache is dropped (next call rescan walks the new
        vault); the persisted ``catalog.json`` on disk is untouched.

        In-flight acquire sessions are preserved on purpose: their
        state lives on the session object itself, and the user
        explicitly asked not to drop them across a config refresh.

        Running services are unaffected — they're separate OS
        processes. ``service_status()`` re-queries tmux/docker on
        every call, so the dashboard keeps showing them as running.
        The user must restart the affected service on its own page
        to pick up new options.

        Construct-first, swap-last: if the new ``Settings()`` raises
        (bad pydantic value) or either registry raises (plugin
        construction failure), the existing facade state is intact
        and the exception propagates.
        """
        # Merge any per-path overrides on top of the existing
        # ``PathsSettings`` so the constructor kwargs don't outvote
        # the override file. Other layers (real env, .env) still
        # take effect because we don't touch them here.
        merged_paths = _merge_paths_with_overrides(self._settings.paths)
        new_settings = _build_settings(paths=merged_paths)
        new_sources = SourceRegistry(new_settings)
        new_services = ServiceRegistry(new_settings)
        new_catalog_service = CatalogService(
            new_sources,
            catalog_path=new_settings.paths.state_dir / "catalog.json",
        )
        # Atomic swap — only after every constructor succeeded.
        self._settings = new_settings
        self._source_registry = new_sources
        self._service_registry = new_services
        self._catalog_service = new_catalog_service
        self._catalog_cache = None
        self._catalog_cache_mtime = None
        # The backup job manager points at the state dir — it moves with
        # it (ADR-050).
        self._backup_jobs = BackupJobManager(new_settings.paths.state_dir)

    def snapshot_settings(self) -> list[SettingSnapshot]:
        """Framework knobs the Settings page renders, with their resolved
        values and the precedence layer each one came from.

        Returns settings the page actually exposes today: paths and
        per-source ``local_path``s. Service-specific knobs stay on
        each service's own page (ADR-034).
        """
        from .settings import user_overrides_path

        paths = self._settings.paths
        env_overrides = read_user_overrides(user_overrides_path(paths))
        snapshots: list[SettingSnapshot] = []

        # Path knobs. Each renders as an editable text field.
        path_knobs: list[tuple[str, Path, str]] = [
            (
                "vault_path",
                paths.vault_path or paths.resolved_vault_path,
                "GENESIS_PATHS__VAULT_PATH",
            ),
            (
                "media_vault_path",
                paths.media_vault_path or paths.resolved_media_vault_path,
                "GENESIS_PATHS__MEDIA_VAULT_PATH",
            ),
            (
                "backup_path",
                paths.backup_path or paths.resolved_backup_path,
                "GENESIS_PATHS__BACKUP_PATH",
            ),
            ("data_dir", paths.data_dir, "GENESIS_PATHS__DATA_DIR"),
            ("config_dir", paths.config_dir, "GENESIS_PATHS__CONFIG_DIR"),
            ("cache_dir", paths.cache_dir, "GENESIS_PATHS__CACHE_DIR"),
            ("state_dir", paths.state_dir, "GENESIS_PATHS__STATE_DIR"),
            ("log_dir", paths.log_dir, "GENESIS_PATHS__LOG_DIR"),
        ]
        for name, value, env_key in path_knobs:
            source = self._classify_source(env_key, env_overrides, value)
            snapshots.append(
                SettingSnapshot(
                    name=f"paths.{name}",
                    value=value,
                    source=source,
                    override_key=env_key,
                    override_path=value,
                )
            )

        # Backup knobs (ADR-050). The scalars ride the same override
        # layer as the paths, so the page's "Save overrides" button
        # covers them.
        backup_knobs: list[tuple[str, Any, str]] = [
            ("backup.keep", self._settings.backup.keep, "GENESIS_BACKUP__KEEP"),
            (
                "backup.restart_batch",
                self._settings.backup.restart_batch,
                "GENESIS_BACKUP__RESTART_BATCH",
            ),
            (
                "backup.stop_timeout_s",
                self._settings.backup.stop_timeout_s,
                "GENESIS_BACKUP__STOP_TIMEOUT_S",
            ),
        ]
        for name, value, env_key in backup_knobs:
            source = self._classify_source(env_key, env_overrides, value)
            snapshots.append(
                SettingSnapshot(
                    name=name,
                    value=value,
                    source=source,
                    override_key=env_key,
                    override_path=None,
                )
            )

        # Per-source local_path knobs. Use the resolved local_path the
        # registry actually built for each source, so the UI shows
        # what's in effect rather than what's configured (the framework
        # may have applied vault_subdir or the legacy MODELS_ROOT
        # fallback).
        for info in self.list_sources():
            src = self.source(info.name)
            env_key = f"GENESIS_SOURCES__{info.name.upper()}__LOCAL_PATH"
            source = self._classify_source(env_key, env_overrides, src.local_path)
            snapshots.append(
                SettingSnapshot(
                    name=f"sources.{info.name}.local_path",
                    value=src.local_path,
                    source=source,
                    override_key=env_key,
                    override_path=src.local_path,
                )
            )

        return snapshots

    @staticmethod
    def _classify_source(env_key: str, env_overrides: dict[str, str], resolved: Any) -> str:
        """Where the resolved value of one knob came from.

        The introspection is approximate: pydantic-settings doesn't
        expose per-key source attribution, so we walk the override
        file ourselves and label accordingly. Real env > override
        file > ``.env`` > default. We only label "user_overrides"
        when the override file actually carries that key.
        """
        import os

        if env_key in os.environ:
            return "env"
        if env_key in env_overrides:
            return "user_overrides"
        # We can't easily distinguish ``.env`` from defaults without
        # re-walking ``.env``. The page treats unknown provenance as
        # "default"; users can spot a value they think came from
        # elsewhere and inspect the file by hand.
        return "default"

    # --- Catalog ------------------------------------------------------------

    def rescan_catalog(self) -> Catalog:
        """Re-walk the vault and return the unified catalog. Updates the cache."""
        self._catalog_cache = self._catalog_service.rescan()
        self._catalog_cache_mtime = self._catalog_file_mtime()
        return self._catalog_cache

    def _catalog_file_mtime(self) -> int | None:
        """``st_mtime_ns`` of the persisted catalog file, or ``None`` when absent."""
        try:
            return (self._settings.paths.state_dir / "catalog.json").stat().st_mtime_ns
        except OSError:
            return None

    def catalog(self) -> Catalog:
        """Return the most recently scanned catalog, scanning on first call.

        When the cache is warm, the persisted file's mtime is re-validated:
        a rewrite by another process reloads the cache. A failed reload
        (mid-write, corrupt, deleted) keeps the existing cache. Use
        :meth:`rescan_catalog` to force a fresh walk.
        """
        if self._catalog_cache is None:
            # Try the persisted file first; fall back to a fresh rescan.
            from .utils.catalog_io import load_catalog

            loaded = load_catalog(self._settings.paths.state_dir / "catalog.json")
            if loaded is not None:
                self._catalog_cache = loaded
            else:
                self._catalog_cache = self._catalog_service.rescan()
            self._catalog_cache_mtime = self._catalog_file_mtime()
            return self._catalog_cache
        mtime = self._catalog_file_mtime()
        if mtime is not None and mtime != self._catalog_cache_mtime:
            from .utils.catalog_io import load_catalog

            loaded = load_catalog(self._settings.paths.state_dir / "catalog.json")
            if loaded is not None:
                self._catalog_cache = loaded
                self._catalog_cache_mtime = mtime
            # On failure, keep the cache and the recorded mtime so the
            # next call retries the reload.
        return self._catalog_cache

    def delete_model(self, source: str, name: str) -> None:
        """Delete ``name`` from ``source``: removes entry from catalog and wipes the directory.

        Raises:
            ValueError: no entry matching (source, name) exists.
        """
        from .utils.catalog_io import save_catalog

        catalog = self.catalog()
        entry = next(
            (e for e in catalog.entries if e.source == source and e.name == name),
            None,
        )
        if entry is None:
            raise ValueError(f"No entry found for {source}/{name}")

        directory = Path(entry.directory)
        if directory.exists():
            shutil.rmtree(directory)

        catalog.entries.remove(entry)
        save_catalog(self._settings.paths.state_dir / "catalog.json", catalog)
        self._catalog_cache_mtime = self._catalog_file_mtime()

    # --- Source / service inspection (for UI / CLI listings) ---------------

    def source(self, name: str) -> ModelSource:
        return self._source_registry.get(name)

    def service(self, name: str) -> InferenceService:
        return self._service_registry.get(name)

    def start_acquire(self, source_name: str, repo_id: str) -> AcquireSession:
        """Begin acquiring ``repo_id`` from ``source_name``.

        The session is registered centrally so ``list_acquire_sessions``
        and the per-source session-list page can see it. The caller
        keeps a direct reference to the session object; cancellation and
        step retrieval work on that reference, not on the id.
        """
        session = self._source_registry.get(source_name).start_acquire(repo_id)
        sid = uuid.uuid4().hex
        session._facade_id = sid  # type: ignore[attr-defined]
        self._sessions[sid] = (source_name, session)
        return session

    def acquire_step(self, session: AcquireSession):
        return session.view()

    def submit_acquire(self, session: AcquireSession, choice):
        session.submit(choice)

    def cancel_acquire(self, session: AcquireSession) -> None:
        """Cancel an in-flight session. Idempotent."""
        session.cancel()

    def list_acquire_sessions(self, source_name: str | None = None) -> list[dict]:
        """Return summaries of non-terminal sessions.

        Each entry: ``id``, ``source``, ``repo_id``, ``state``, ``session``.
        Terminal sessions (complete / failed / cancelled) are dropped from
        the registry as a side effect.
        """
        out: list[dict] = []
        for sid, (src, sess) in list(self._sessions.items()):
            try:
                view = sess.view()
            except Exception:  # noqa: BLE001 — stale session; skip
                self._sessions.pop(sid, None)
                continue
            if view.kind in _TERMINAL_KINDS:
                self._sessions.pop(sid, None)
                continue
            if source_name is not None and src != source_name:
                continue
            out.append(
                {
                    "id": sid,
                    "source": src,
                    "repo_id": getattr(sess, "repo_id", "?"),
                    "state": view.kind,
                    "session": sess,
                }
            )
        return out

    def regenerate_service_config(self, service_name: str) -> bool:
        """Regenerate one service's config against the current catalog."""
        return self._service_registry.get(service_name).regenerate_config(self.catalog())

    def list_sources(self) -> list[SourceInfo]:
        """Return display info for every registered source."""
        return [
            SourceInfo(
                name=src.name,
                display_name=src.display_name,
                can_acquire=src.can_acquire,
                is_available=src.is_available(),
            )
            for src in self._source_registry.all()
        ]

    def list_services(self) -> list[ServiceInfo]:
        """Return display info for every registered service, regardless of enabled state.

        Used by the Service Catalog page (a meta-view that must show
        disabled services too). For the dashboard and sidebar use
        :meth:`list_enabled_services`.
        """
        return [
            ServiceInfo(
                name=svc.name,
                display_name=svc.display_name,
                capabilities=svc.capabilities(),
                category=svc.category,
                description=svc.description,
                canonical_name=svc.canonical_name(),
                ports=svc.service_ports(),
            )
            for svc in self._service_registry.all()
        ]

    def list_enabled_services(self) -> list[ServiceInfo]:
        """Return display info for enabled services only.

        The dashboard and the sidebar both filter to enabled services
        (ADR-029). Disabled services are absent from these surfaces and
        can only be reached via the Service Catalog page.
        """
        enabled = self._service_registry.enabled_names()
        return [
            ServiceInfo(
                name=svc.name,
                display_name=svc.display_name,
                capabilities=svc.capabilities(),
                category=svc.category,
                description=svc.description,
                canonical_name=svc.canonical_name(),
                ports=svc.service_ports(),
            )
            for svc in self._service_registry.all()
            if svc.name in enabled
        ]

    def start_service(self, name: str, *, config: dict | None = None):
        """Start the service, materialising ``config`` first when present.

        ADR-038. Behaviour:

        - Not installed → delegate to ``install_service()`` first.
        - Running → stop, then start.
        - Not running → start.
        - ``config`` non-None → set
          ``svc._pending_orchestrator_config = config`` before invoking
          ``start()``; the ``materialize_orchestrator_config`` pre-start
          hook (if declared) consumes it during the start sequence.
          Cleared in a ``finally`` block so a single failed start
          doesn't leave state on the service instance.
        - Start failure after materialisation raises ``RuntimeError``;
          the on-disk config has been written and the service is
          stopped. The route layer translates this to ``500``.
        - A config body carrying an ``options`` section applies those
          values to the service's own options before the start (see
          :meth:`_apply_orchestrator_options`).
        - A start re-reads the service's on-disk options and rebuilds the
          instance when they changed (ADR-057), so a direct sidecar edit
          takes effect on the next plain restart.
        - A start re-resolves the flat option layer first (ADR-057), so a
          hand-edited ``GENESIS_SERVICES__*`` key is honoured too. The
          re-resolve runs **before** the stop, so a malformed override
          file cannot take a running container down.
        """
        svc = self._service_registry.get(name)  # KeyError → 404

        # ADR-057: the flat layer is a construction-time snapshot — re-resolve
        # it before the action, and before the stop, so a broken file fails
        # the action without taking the container down.
        self.refresh_service_options()

        if not svc.is_available():
            self.install_service(name)

        if svc.is_running():
            stop_result = svc.stop()
            if not stop_result.ok:
                from .contracts import StartResult as _SR

                return _SR(
                    ok=False,
                    message=f"failed to stop before start: {stop_result.message}",
                )

        svc = self._apply_orchestrator_options(name, config)
        # ADR-057: the on-disk options are authoritative — converge the
        # in-memory instance with them before the start.
        svc = self._service_registry.refresh_options(name)
        svc._pending_orchestrator_config = config
        try:
            return svc.start()
        finally:
            svc._pending_orchestrator_config = None

    def _apply_orchestrator_options(self, name: str, config: dict | None):
        """Apply the config body's ``options`` section to the service.

        A shared-utility config body may carry an ``options`` key: the
        values the service's own options should take (the ingress
        proxy's DNS provider, DNS credential and ACME e-mail). They
        are written to the service's override sidecar — the same store
        the Configure panel writes to (ADR-036) — and the service is
        rebuilt so the next start renders the new values.

        Nothing happens when the body has no ``options`` section: the
        service keeps whatever its options currently say — the
        orchestrator's push is not a writer. A start still re-reads the
        service's on-disk options and rebuilds the instance when they
        changed (ADR-057).
        """
        section = (config or {}).get("options")
        if not isinstance(section, dict) or not section:
            return self._service_registry.get(name)

        from .utils.config_overrides import read_service_overrides, service_overrides_path

        path = service_overrides_path(self._settings.paths.config_dir, name)
        merged = {**read_service_overrides(path), **section}
        self.write_service_overrides(name, merged)

        try:
            return self._service_registry.rebuild(name)
        except KeyError as exc:
            raise RuntimeError(
                f"cannot apply orchestrator options to {name!r}: "
                "only declarative services expose an options schema"
            ) from exc

    def restart_service(self, name: str, *, config: dict | None = None):
        """Convenience for start with optional config.

        ADR-038. Implemented as ``start_service(name, config=config)``;
        the orchestrator can issue stop + start separately if it wants
        tighter control. The file lands on disk during the start hook;
        the freshly-started container picks it up on boot. A plain restart
        (no body) re-reads the service's on-disk options first (ADR-057).
        """
        return self.start_service(name, config=config)

    def stop_service(self, name: str):
        return self._service_registry.get(name).stop()

    def install_service(self, name: str) -> dict:
        """Install the service — every artifact it needs to run.

        ADR-038, amended by ADR-049. Idempotent: returns
        ``{"installed": True, "version": ...}`` if the service's
        installables are all present, with the resolved version.

        Raises:
            KeyError: ``name`` is not a registered service (route → 404).
            ServiceCapabilityError: ``can_install`` is False or
                ``installs()`` is empty (route → 409).
            InstallInProgressError: another caller is mid-install for
                this service (route → 503). Caller should retry.
            RuntimeError: the underlying acquire session reached a
                terminal ``failed`` or ``cancelled`` state (route → 500).
        """
        svc = self._service_registry.get(name)  # KeyError → 404
        caps = svc.capabilities()
        installables = svc.installs()
        if not caps.can_install or not installables:
            raise ServiceCapabilityError(f"service {name!r} cannot be installed")

        primary = svc.primary_installable()
        if primary is None:
            raise ServiceCapabilityError(f"service {name!r} has no primary installable")

        if not svc.missing_installables():
            return {
                "installed": True,
                "version": primary.installed_version(),
            }

        # Per-service install lock. Process-local — sufficient under
        # ADR-033's single-uvicorn-worker rule. Held across the wait so
        # a second caller gets 503 immediately rather than queueing.
        lock = self._install_lock_for(name)
        if not lock.acquire(blocking=False):
            raise InstallInProgressError(f"install already in progress for {name!r}")

        try:
            session = svc.service_install()
            if session is None:
                raise ServiceCapabilityError(f"service {name!r} has nothing to install")
            final = session.wait()
            if final.kind == AcquireStateKind.FAILED:
                raise RuntimeError(f"install failed: {final.error or 'unknown error'}")
            if final.kind == AcquireStateKind.CANCELLED:
                raise RuntimeError("install cancelled")
            return {
                "installed": True,
                "version": primary.installed_version(),
            }
        finally:
            lock.release()

    def _install_lock_for(self, name: str) -> threading.Lock:
        """Return the per-service install lock, creating on first call."""
        lock = self._install_locks.get(name)
        if lock is None:
            lock = threading.Lock()
            self._install_locks[name] = lock
        return lock

    def service_status(self, name: str):
        return self._service_registry.get(name).status()

    def rebuild_service(self, name: str) -> InferenceService:
        """Re-construct a single service against current options.

        Refuses if the service is currently running — stop it first.
        The ``configure`` panel's ``Apply`` button calls this after
        persisting the options; ``Apply & restart`` wraps it with
        stop + start so the new config takes effect immediately.

        The flat option layer is re-resolved first (ADR-057), so the
        rebuild sees the current override file.
        """
        self.refresh_service_options()
        return self._service_registry.rebuild(name)

    def read_service_overrides(self, name: str) -> dict[str, Any]:
        """Read the per-service override JSON sidecar for ``name``.

        The sidecar is the service's own override file: it carries every
        option of that service — scalars and maps alike (ADR-057). The
        ``configure`` panel overlays these live values on the instance's
        ones, so the form shows what the service will run with.
        """
        from .utils.config_overrides import read_service_overrides, service_overrides_path

        return read_service_overrides(service_overrides_path(self._settings.paths.config_dir, name))

    def write_service_overrides(self, name: str, values: dict[str, Any]) -> None:
        """Atomic write of the per-service override JSON sidecar."""
        from .utils.config_overrides import service_overrides_path
        from .utils.config_overrides import write_service_overrides as _w

        _w(service_overrides_path(self._settings.paths.config_dir, name), values)

    def collect_metrics(self):
        from .utils.collectors.metrics import collect_metrics as _collect

        return _collect()

    def collect_host_info(self):
        from .utils.collectors.host_info import collect_host_info as _collect

        return _collect()

    # --- Backups (ADR-050) ---------------------------------------------------

    @property
    def backup_jobs(self) -> BackupJobManager:
        """The backup job manager — the on-disk job states live under it."""
        return self._backup_jobs

    def backup_settings(self) -> EffectiveBackupSettings:
        """The effective backup settings: the env layer's scalars plus the sidecar's lists."""
        raw = read_backup_settings(backup_settings_path(self._settings.paths.config_dir))
        scalars = self._settings.backup
        return resolve_backup_settings(
            keep=scalars.keep,
            restart_batch=scalars.restart_batch,
            stop_timeout_s=scalars.stop_timeout_s,
            sidecar=raw,
        )

    def read_backup_settings(self) -> dict[str, Any]:
        """The node-level backup settings sidecar as a dict."""
        return read_backup_settings(backup_settings_path(self._settings.paths.config_dir))

    def write_backup_settings(self, values: dict[str, Any]) -> None:
        """Atomic write of the node-level backup settings sidecar."""
        write_backup_settings(backup_settings_path(self._settings.paths.config_dir), values)

    def backup_path(self) -> Path:
        """Where the archives live."""
        return self._settings.paths.resolved_backup_path

    def _service_roots(self) -> list[ServiceRoots]:
        """Every registered service's worker-side directories."""
        paths = self._settings.paths
        roots: list[ServiceRoots] = []
        for svc in self._service_registry.all():
            slug = svc.name.replace("_", "-")
            roots.append(
                ServiceRoots(
                    name=svc.name,
                    slug=slug,
                    data_dir=paths.data_dir / slug,
                    config_dir=paths.config_dir / slug,
                    state_dir=paths.state_dir / slug,
                    overrides_path=(paths.config_dir / "services" / f"{svc.name}.overrides.json"),
                )
            )
        return roots

    def backup_scope(self, *, include_vaults: bool | None = None) -> list[ScopeEntry]:
        """The scope one run would archive.

        ``include_vaults`` overrides the standing opt-in for this one
        call — the vaults are huge, so they are per-invocation.
        """
        from dataclasses import replace

        settings = self.backup_settings()
        scope_settings = settings.scope
        if include_vaults is not None:
            scope_settings = replace(scope_settings, include_vaults=include_vaults)
        vault_paths: list[Path] = []
        if scope_settings.include_vaults:
            vault_paths = [
                self._settings.paths.resolved_vault_path,
                self._settings.paths.resolved_media_vault_path,
            ]
        return resolve_scope(
            self._service_roots(),
            scope_settings,
            enabled=sorted(self._service_registry.enabled_names()),
            vault_paths=vault_paths,
        )

    def backup_archives(self) -> list[BackupArchive]:
        """The stored archives, newest first."""
        from .utils.backups.rotate import is_managed_archive

        backup_dir = self.backup_path()
        state = read_backup_state(self._settings.paths.state_dir)
        known = {record.name: record for record in state.archives}
        out: list[BackupArchive] = []
        try:
            paths = sorted(backup_dir.iterdir())
        except OSError:
            return []
        for path in paths:
            if not path.is_file() or not path.name.endswith(".tar.gz"):
                continue
            record = known.get(path.name)
            try:
                size = path.stat().st_size
            except OSError:
                continue
            out.append(
                BackupArchive(
                    name=path.name,
                    path=path,
                    size_bytes=size,
                    created_at=record.created_at if record else "",
                    sha256=record.sha256 if record else None,
                    verified=bool(record.verified) if record else False,
                )
            )
        out.sort(key=lambda a: (is_managed_archive(a.name), a.name), reverse=True)
        return out

    def backup_preflight(self, *, include_vaults: bool | None = None) -> list[dict[str, Any]]:
        """The ownership audit of the scope: who owns it, what the worker can read.

        The paths the Docker daemon created as root are named here,
        with the command that fixes them — before a run, not after a
        failed one.
        """
        from .utils.backups.preflight import audit_scope

        settings = self.backup_settings()
        entries = self.backup_scope(include_vaults=include_vaults)
        return [
            audit.to_dict()
            for audit in audit_scope(entries, exclude_globs=settings.scope.exclude_globs)
        ]

    def backup_status(self) -> dict[str, Any]:
        """The whole status: the settings, the archives, the last report, the in-flight job."""
        state = read_backup_state(self._settings.paths.state_dir)
        in_flight = self._backup_jobs.in_flight()
        return {
            "settings": self.backup_settings().to_dict(),
            "archives": [archive.to_dict() for archive in self.backup_archives()],
            "last_report": state.last_report or None,
            "job": in_flight[0].to_dict() if in_flight else None,
            "preflight": self.backup_preflight(),
        }

    def backup_job(self, job_id: str) -> BackupJobView | None:
        """One job's state, progress log and report."""
        return self._backup_jobs.get(job_id)

    def _backup_handles(self) -> list[ServiceHandle]:
        """The enabled services, as quiesce handles."""
        return list(self._service_registry.enabled())

    def start_backup(self, *, include_vaults: bool | None = None) -> str:
        """Start a backup run. Returns the job id.

        Raises:
            BackupInProgressError: a run is already in flight on this node.
        """
        from .utils.backups.job import BackupInProgressError

        if self._backup_jobs.in_flight():
            raise BackupInProgressError("a backup run is already in flight on this node")

        settings = self.backup_settings()
        entries = self.backup_scope(include_vaults=include_vaults)
        backup_dir = self.backup_path()
        state_dir = self._settings.paths.state_dir
        services = self._backup_handles()
        hostname = socket.gethostname()
        # The preflight is taken here, before the run starts: the
        # operator learns which paths the worker cannot read from the
        # job's log and the run's report.
        preflight = self.backup_preflight(include_vaults=include_vaults)

        def work(context: JobContext) -> Any:
            request = BackupRunRequest(
                backup_dir=backup_dir,
                state_dir=state_dir,
                entries=entries,
                services=services,
                keep=settings.keep,
                restart_batch=settings.restart_batch,
                stop_timeout_s=settings.stop_timeout_s,
                exclude_globs=settings.scope.exclude_globs,
                hostname=hostname,
                worker_version=_worker_version(),
                preflight=preflight,
            )
            return run_backup(
                request,
                log=context.log,
                is_cancelled=context.cancelled,
            )

        return self._backup_jobs.start("backup", work)

    def start_restore(
        self, archive_name: str, *, confirm: bool, allow_host_mismatch: bool = False
    ) -> str:
        """Restore a stored archive. Returns the job id.

        Raises:
            ValueError: the confirmation was not given, or the archive
                does not exist.
            BackupInProgressError: a run is already in flight.
        """
        from .utils.backups.job import BackupInProgressError

        if not confirm:
            raise ValueError("a restore needs an explicit confirmation")
        if self._backup_jobs.in_flight():
            raise BackupInProgressError("a backup run is already in flight on this node")

        archive = self._resolve_archive(archive_name)
        settings = self.backup_settings()
        backup_dir = self.backup_path()
        state_dir = self._settings.paths.state_dir
        services = self._backup_handles()
        hostname = socket.gethostname()
        paths = self._settings.paths
        # The roots the archive's recorded source paths must sit under.
        # The operator's extra paths are part of the scope, so they are
        # allowed too — and the vaults, because a vault-inclusive
        # archive must be restorable (the opt-in is per invocation: an
        # archive may carry the vaults even when the standing setting
        # says otherwise).
        allowed_roots = [paths.data_dir, paths.config_dir, paths.state_dir]
        allowed_roots.extend(
            entry.source
            for entry in self.backup_scope(include_vaults=True)
            if entry.kind == "extra"
        )
        # The preflight names the live paths the worker cannot replace
        # before anything is touched: a restore over a root-owned
        # directory leaves the pre-restore copy behind and does not
        # carry the excluded paths over.
        preflight = self.backup_preflight()

        def work(context: JobContext) -> Any:
            request = RestoreRunRequest(
                backup_dir=backup_dir,
                state_dir=state_dir,
                archive=archive,
                services=services,
                restart_batch=settings.restart_batch,
                stop_timeout_s=settings.stop_timeout_s,
                allowed_roots=allowed_roots,
                allow_host_mismatch=allow_host_mismatch,
                hostname=hostname,
                preflight=preflight,
            )
            return run_restore(
                request,
                log=context.log,
                is_cancelled=context.cancelled,
            )

        return self._backup_jobs.start("restore", work)

    def backup_archive_path(self, archive_name: str) -> Path:
        """The archive's path inside the backup directory.

        Raises:
            ValueError: the name is not one of the stored archives (a
                path that escapes the backup directory is refused too).
        """
        return self._resolve_archive(archive_name)

    def backup_archive_gaps(self, archive_name: str) -> list[str]:
        """The paths an archive does not hold — its gaps.

        The index carries the gaps of every archive this node knows
        about — the ones it built and the ones it stored. An archive
        with no record has its manifest read instead: the manifest is
        the archive's last member, and reading it decompresses the whole
        archive, so it is the fallback and not the common path.
        """
        state = read_backup_state(self._settings.paths.state_dir)
        for record in state.archives:
            if record.name == archive_name:
                return list(record.skipped_paths)
        from .utils.backups.archive import read_manifest

        try:
            manifest = read_manifest(self._resolve_archive(archive_name))
        except (OSError, TypeError, ValueError):
            return []
        raw = manifest.get("skipped")
        if not isinstance(raw, list):
            return []
        out: list[str] = []
        for item in raw:
            path = str(item.get("path", "")) if isinstance(item, dict) else str(item)
            if path:
                out.append(path)
        return out

    def save_uploaded_archive(self, payload: bytes, filename: str) -> str:
        """Write an uploaded archive into the backup directory.

        Returns the archive's name. The restore then takes the same
        path as a stored archive.

        The archive's gaps are read once, here, and recorded in the
        index: the manifest is the archive's last member, so reading it
        later would decompress the whole archive on every render of
        the restore panel.
        """
        backup_dir = self.backup_path()
        backup_dir.mkdir(parents=True, exist_ok=True)
        # The directory holds secrets-bearing archives — 0700, like the
        # run path's (ADR-050 §4).
        try:
            os.chmod(backup_dir, 0o700)
        except OSError:
            pass
        name = Path(filename or "uploaded.tar.gz").name.replace("/", "_")
        if not name.endswith(".tar.gz"):
            name += ".tar.gz"
        target = backup_dir / name
        target.write_bytes(payload)
        target.chmod(0o600)
        self._record_uploaded_archive(target)
        return target.name

    def _record_uploaded_archive(self, path: Path) -> None:
        """Add an uploaded archive to the index, with its gaps.

        The gaps come from the archive's manifest — read once, here.
        A manifest that cannot be read (the upload is not an archive)
        leaves the record without gaps; the restore reports the file
        itself.
        """
        from .utils.backups.archive import read_manifest

        gaps: list[str] = []
        try:
            manifest = read_manifest(path)
        except (OSError, TypeError, ValueError):
            manifest = {}
        raw = manifest.get("skipped")
        if isinstance(raw, list):
            for item in raw:
                gap = str(item.get("path", "")) if isinstance(item, dict) else str(item)
                if gap:
                    gaps.append(gap)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        record = BackupArchiveRecord(
            name=path.name,
            size_bytes=size,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            skipped_paths=tuple(gaps[:REPORTED_SKIP_LIMIT]),
            skipped_count=len(gaps),
        )
        state_dir = self._settings.paths.state_dir
        try:
            with node_backup_lock(state_dir, timeout_s=1.0):
                state = read_backup_state(state_dir)
                archives = [a for a in state.archives if a.name != record.name]
                archives.append(record)
                archives.sort(key=lambda a: a.name)
                write_backup_state(
                    state_dir,
                    BackupState(archives=tuple(archives), last_report=state.last_report),
                )
        except (OSError, BackupBusyError):
            # The index is busy — the manifest is the fallback then.
            return

    def _resolve_archive(self, archive_name: str) -> Path:
        """The archive's path inside the backup directory. Refuses a traversal."""
        backup_dir = self.backup_path()
        candidate = (backup_dir / archive_name).resolve()
        try:
            candidate.relative_to(backup_dir.resolve())
        except (ValueError, OSError) as exc:
            raise ValueError(f"unknown archive: {archive_name}") from exc
        if not candidate.is_file():
            raise ValueError(f"unknown archive: {archive_name}")
        return candidate


def _worker_version() -> str:
    """The worker's version string, for the archive manifest."""
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            return version("my-agent-backend")
        except PackageNotFoundError:
            return "0.0.0"
    except ImportError:  # pragma: no cover — importlib.metadata is stdlib on 3.11
        return "0.0.0"


def _build_settings(paths: PathsSettings | None = None) -> Settings:
    """Build a fresh ``Settings`` instance from current env + overrides.

    Used by both the initial ``GenesisWorker()`` path and by
    :meth:`GenesisWorker.refresh_config`. Centralised so the two
    call sites construct identically.

    ``paths`` lets the caller preserve a custom path layout across
    refreshes — tests and embedded uses pass their hermetic layout;
    production callers omit it and let env / XDG defaults apply.
    """
    from .settings import Settings as _Settings

    if paths is None:
        return _Settings()
    return _Settings(paths=paths)


def _merge_paths_with_overrides(paths: PathsSettings) -> PathsSettings:
    """Re-read the override file and apply any per-path keys on top
    of the existing ``PathsSettings``.

    The Settings page's framework knobs all flow through here:
    ``GENESIS_PATHS__VAULT_PATH``, ``GENESIS_PATHS__DATA_DIR``, etc.
    Per-source ``local_path`` knobs are not path-level fields on
    ``PathsSettings`` — they're sources-level options, picked up by
    the registry via ``ctx.options`` after Settings construction.

    Without this merge, ``Settings(paths=...)`` constructor kwargs
    would outvote the override file (constructor > file per ADR
    precedence). The override file is supposed to win over the
    initial ``PathsSettings`` we constructed the worker with.
    """
    from .settings import USER_OVERRIDES_FILENAME
    from .settings import PathsSettings as _PS

    overrides = read_user_overrides(paths.config_dir / USER_OVERRIDES_FILENAME)
    if not overrides:
        return paths
    fields = paths.model_dump()
    mapping = {
        "GENESIS_PATHS__VAULT_PATH": "vault_path",
        "GENESIS_PATHS__MEDIA_VAULT_PATH": "media_vault_path",
        "GENESIS_PATHS__BACKUP_PATH": "backup_path",
        "GENESIS_PATHS__DATA_DIR": "data_dir",
        "GENESIS_PATHS__CONFIG_DIR": "config_dir",
        "GENESIS_PATHS__CACHE_DIR": "cache_dir",
        "GENESIS_PATHS__STATE_DIR": "state_dir",
        "GENESIS_PATHS__LOG_DIR": "log_dir",
    }
    for env_key, field_name in mapping.items():
        if env_key not in overrides:
            continue
        value = overrides[env_key].strip()
        # An empty value is "unset", not "the current directory":
        # pydantic coerces "" to ``Path(".")``. The optional paths take
        # it as unset; the required ones keep their current value.
        if not value:
            if field_name in _OPTIONAL_PATH_FIELDS:
                fields[field_name] = None
            continue
        fields[field_name] = value
    return _PS(**fields)


def _default_settings() -> Settings:
    """Backward-compat alias for :func:`_build_settings`.

    Kept as a separate name to preserve the existing call site's
    readability (``GenesisWorker.__init__`` reads
    ``_default_settings()`` more clearly than ``_build_settings()``).
    """
    return _build_settings()


__all__ = ["GenesisWorker"]
