"""Plugin registries — the framework's construction point for sources and services."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from collections.abc import Callable, Iterable, Iterator
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, TypeVar, cast

from .contracts import (
    InferenceService,
    ModelSource,
    Plugin,
    ServiceContext,
    SourceContext,
)
from .utils.ports import NodePortAllocator, framework_ports
from .utils.process.docker import container_port_bindings
from .utils.state.enabled_services import (
    FileKey,
    enabled_set_key,
    read_enabled_snapshot,
    save_enabled_set,
)

if TYPE_CHECKING:
    from .settings import Settings

_SOURCES_PKG = "genesis_worker.sources"
_SERVICES_PKG = "genesis_worker.services"

P = TypeVar("P", bound=Plugin)


def _plugin_classes(package: str, base: type[P]) -> Iterator[type[P]]:
    """Yield each concrete ``base`` subclass exported by a subpackage of ``package``."""
    pkg = importlib.import_module(package)
    assert pkg.__path__ is not None
    for mod_info in pkgutil.iter_modules(pkg.__path__):
        name = mod_info.name
        if not name or name.startswith("_"):
            continue
        module = importlib.import_module(f"{package}.{name}")
        cls = _find_plugin_class(module, base)
        if cls is not None:
            yield cls


def _declarative_spec_paths(services_pkg: str) -> list[Path]:
    """Every ``*.yaml`` under ``<services_pkg>/_declarative/``.

    Phase 3 will populate ``services/_declarative/`` with the real
    service YAMLs; phase 2 only walks an empty marker package, so the
    helper exists but yields nothing yet.
    """
    pkg = importlib.import_module(services_pkg)
    assert pkg.__path__ is not None
    pkg_path = Path(pkg.__path__[0])
    declarative_dir = pkg_path / "_declarative"
    if not declarative_dir.is_dir():
        return []
    return sorted(p for p in declarative_dir.glob("*.yaml") if p.is_file())


def _find_plugin_class(module: ModuleType, base: type[P]) -> type[P] | None:
    for _, attr in inspect.getmembers(module, inspect.isclass):
        if issubclass(attr, base) and attr is not base and not inspect.isabstract(attr):
            return attr
    return None


class _Registry:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._instances: dict[str, Plugin] = {}

    def _dirs(self, cls: type[Plugin]) -> dict[str, Path]:
        p = self._settings.paths
        return {
            "data_dir": p.data_dir / cls.dir_name,
            "config_dir": p.config_dir / cls.dir_name,
            "cache_dir": p.cache_dir / cls.dir_name,
            "state_dir": p.state_dir / cls.dir_name,
            "log_dir": p.log_dir / cls.dir_name,
        }

    def _common_kwargs(self, cls: type[Plugin]) -> dict:
        """Fields every PluginContext receives.

        Both SourceRegistry and ServiceRegistry use this so the
        source-side ``_resolve_local_path`` and the service-side
        options lookup remain the only per-axis differences (ADR-023).

        ``host_info`` is shared across every plugin so a single
        snapshot — including hardware probes that are best done
        once per worker startup — covers all consumers.
        """
        from .utils.collectors.host_info import collect_host_info

        return {
            "name": cls.name,
            "repo_root": self._settings.paths.resolved_repo_root,
            "secrets": self._settings.secrets.accessor(),
            "vault_path": self._settings.paths.resolved_vault_path,
            "host_info": collect_host_info(),
            **self._dirs(cls),
        }

    def get(self, name: str):
        return self._instances[name]

    def all(self) -> list:
        return list(self._instances.values())


class SourceRegistry(_Registry):
    """Constructs and holds one instance of every discovered source plugin."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        for cls in _plugin_classes(_SOURCES_PKG, ModelSource):
            build = cast("Callable[[SourceContext], ModelSource]", cls)
            self._instances[cls.name] = build(self._context(cls))

    def _context(self, cls: type[ModelSource]) -> SourceContext:
        options = self._settings.options_for("sources", cls.name)
        return SourceContext(
            local_path=self._resolve_local_path(cls, options),
            options=options,
            **self._common_kwargs(cls),
        )

    def _resolve_local_path(self, cls: type[ModelSource], options: dict) -> Path:
        """Explicit absolute > explicit relative to vault > ``vault_subdir`` default."""
        raw = options.get("local_path")
        if raw is not None:
            local_path = Path(raw)
            if local_path.is_absolute():
                return local_path
            return self.vault_path / local_path
        return self.vault_path / cls.vault_subdir

    def get(self, name: str) -> ModelSource:
        return self._instances[name]  # type: ignore[return-value]

    def all(self) -> list[ModelSource]:
        return list(self._instances.values())  # type: ignore[arg-type]

    @property
    def vault_path(self) -> Path:
        return self._settings.paths.resolved_vault_path


class ServiceRegistry(_Registry):
    """Constructs and holds one instance of every discovered service plugin.

    Also owns the per-service enabled/disabled set (ADR-029). The set is
    persisted at ``<state_dir>/enabled_services.yaml``; on first run
    (no file) we bootstrap by auto-enabling every service that reports
    ``is_available() == True``. After that the set is user-controlled.

    The persisted file is the authority (ADR-054): the in-memory set is
    a cache of it, re-read when the file's identity changes, so a flip
    in the other worker process (the Streamlit UI vs the FastAPI API)
    converges without a restart.
    """

    def __init__(self, settings: Settings, *, adopt_published_ports: bool = True) -> None:
        super().__init__(settings)
        # The option slice each instance was built from. The sidecar on
        # disk is the authority; the instance is a cache of it (ADR-057).
        self._option_inputs: dict[str, dict[str, Any]] = {}
        # One port allocator per worker (ADR-043). It owns the node-level
        # registry of allocated host ports; every service context carries
        # the handle.
        self._port_allocator = NodePortAllocator(
            settings.paths.state_dir,
            fixed_ports=self._reserved_ports,
            container_bindings=container_port_bindings,
        )
        # Python plugins first (they win duplicate-name conflicts so a
        # service can pin a YAML aside while keeping the Python class).
        for cls in _plugin_classes(_SERVICES_PKG, InferenceService):
            build = cast("Callable[[ServiceContext], InferenceService]", cls)
            ctx = self._context(cls)
            self._instances[cls.name] = build(ctx)
            self._option_inputs[cls.name] = deepcopy(dict(ctx.options))
        # Spec-path map for declarative services so ``rebuild`` can
        # re-run the loader without re-walking the YAMLs (ADR-036).
        self._spec_paths: dict[str, Path] = {}
        # Then declarative YAML specs (ADR-035 phase 2).
        from .utils.services import load_service_spec

        for spec_path in _declarative_spec_paths(_SERVICES_PKG):
            ctx = self._context_for_name(spec_path.stem)
            svc = load_service_spec(spec_path, ctx=ctx)
            if svc.name in self._instances:
                raise ValueError(
                    f"duplicate service name {svc.name!r}: "
                    f"already registered from a Python plugin before {spec_path.name}"
                )
            self._instances[svc.name] = svc
            self._spec_paths[svc.name] = spec_path
            self._option_inputs[svc.name] = deepcopy(dict(ctx.options))
        self._enabled, self._enabled_key = self._load_or_bootstrap_enabled_set()
        self._enabled_key_valid = True
        self._adopt_enabled = adopt_published_ports
        if adopt_published_ports:
            self._adopt_published_ports()

    def _adopt_published_ports(self, services: Iterable[InferenceService] | None = None) -> None:
        """Record the host ports our running containers already publish (ADR-045).

        A service that was running when its spec adopted the marker has no
        allocation record — the record is only written on the start path —
        and would report ``starting`` with no endpoint forever. The running
        container is the truth: its published port is adopted.
        """
        from .utils.services.base import DeclarativeServiceBase

        registry = cast("dict[str, InferenceService]", self._instances)
        targets = [
            svc
            for svc in (services if services is not None else registry.values())
            if isinstance(svc, DeclarativeServiceBase) and svc.declared_port_markers()
        ]
        if not targets:
            return
        bindings = container_port_bindings()  # one snapshot for every service
        for svc in targets:
            for marker, port in svc.published_host_ports(bindings).items():
                try:
                    svc.port_binder().adopt(marker, port)
                except OSError:
                    continue  # a read-only state dir must not stop the worker

    def _context_for_name(self, name: str) -> ServiceContext:
        """Build a ``ServiceContext`` keyed by ``name``.

        Used by both the Python-plugin path (via ``_context(cls)``)
        and the YAML loader (which only has a name string, no class).
        """
        from .utils.collectors.host_info import collect_host_info

        p = self._settings.paths
        return ServiceContext(
            name=name,
            repo_root=p.resolved_repo_root,
            vault_path=p.resolved_vault_path,
            media_vault_path=p.resolved_media_vault_path,
            host_info=collect_host_info(),
            secrets=self._settings.secrets.accessor(),
            options=self._settings.options_for("services", name),
            base_domain=self._settings.base_domain,
            data_dir=p.data_dir / name.replace("_", "-"),
            config_dir=p.config_dir / name.replace("_", "-"),
            cache_dir=p.cache_dir / name.replace("_", "-"),
            state_dir=p.state_dir / name.replace("_", "-"),
            log_dir=p.log_dir / name.replace("_", "-"),
            port_allocator=self._port_allocator,
        )

    def _reserved_ports(self) -> set[int]:
        """The ports the allocator must stay off.

        The framework's own ports plus every registered service's fixed
        host ports — a service that is not running still owns its port,
        so the bind test alone would not catch it. A service that declares
        several ports owns all of them (ADR-051).
        """
        ports = set(framework_ports())
        services = cast("dict[str, InferenceService]", self._instances)
        for svc in services.values():
            ports.update(svc.declared_host_ports())
        return ports

    def _context(self, cls: type[InferenceService]) -> ServiceContext:
        return self._context_for_name(cls.name)

    def _load_or_bootstrap_enabled_set(self) -> tuple[set[str], FileKey | None]:
        """Read the persisted enabled set, or bootstrap on first run.

        Bootstrap rule (ADR-029): on first run (no state file), enable
        every service that reports ``is_available() == True``. This
        matches the user-facing intent ("out of the gate, services are
        disabled until enabled, or already installed and ready to run").
        One-shot — a service installed after bootstrap stays disabled
        until the user enables it on the Service Catalog page.

        Returns the set and the identity of the file version it came
        from, so a read of an existing file is a no-op afterwards. A
        bootstrap write returns no identity: a concurrent publish may
        land between our write and the next read, so the first read
        re-reads the file and adopts what is on disk.
        """
        snapshot = read_enabled_snapshot(self._settings.paths.state_dir)
        if snapshot.readable:
            return set(snapshot.names), snapshot.key
        services = cast("dict[str, InferenceService]", self._instances)
        to_enable = {name for name, svc in services.items() if svc.is_available()}
        save_enabled_set(self._settings.paths.state_dir, to_enable)
        return to_enable, None

    def get(self, name: str) -> InferenceService:
        return self._instances[name]  # type: ignore[return-value]

    def all(self) -> list[InferenceService]:
        return list(self._instances.values())  # type: ignore[arg-type]

    # --- enable / disable (ADR-029, ADR-054) ----------------------------

    def is_enabled(self, name: str) -> bool:
        self._refresh_enabled_set()
        return name in self._enabled

    def enabled_names(self) -> set[str]:
        self._refresh_enabled_set()
        return set(self._enabled)

    def _refresh_enabled_set(self) -> bool:
        """Re-read the state file when its identity changed (ADR-054).

        The file is authoritative; the in-memory set is a cache of it, so
        a flip in the other process is picked up here. A missing or
        corrupt file leaves the last known set in place — it never
        re-bootstraps (the bootstrap is one-shot, at construction only).
        """
        if self._enabled_key_valid and (
            enabled_set_key(self._settings.paths.state_dir) == self._enabled_key
        ):
            return False
        snapshot = read_enabled_snapshot(self._settings.paths.state_dir)
        if not snapshot.readable:
            self._enabled_key = snapshot.key
            self._enabled_key_valid = True
            return False
        changed = snapshot.names != self._enabled
        self._enabled = set(snapshot.names)
        self._enabled_key = snapshot.key
        self._enabled_key_valid = True
        return changed

    def refresh_enabled_set(self) -> bool:
        return self._refresh_enabled_set()

    def enable(self, name: str) -> None:
        """Mark a service enabled. Idempotent. Raises on unknown service."""
        if name not in self._instances:
            raise KeyError(f"unknown service: {name}")
        self._refresh_enabled_set()
        if name in self._enabled:
            return
        self._enabled.add(name)
        # Invalidate before the write: a failed write must not leave a
        # valid key caching content the file never got.
        self._enabled_key_valid = False
        save_enabled_set(self._settings.paths.state_dir, self._enabled)

    def disable(self, name: str) -> None:
        """Mark a service disabled. Refuses when the service is running.

        The running-guard enforces "only services that are not currently
        on can be turned off" at the framework level — a buggy UI can't
        sidestep it. Stops-then-disables is the correct user flow.
        """
        svc = cast("dict[str, InferenceService]", self._instances)[name]
        if svc.is_running():
            raise RuntimeError(
                f"cannot disable {svc.display_name}: service is running — stop it first"
            )
        self._refresh_enabled_set()
        # Idempotent: if already disabled, just skip the persist.
        if name not in self._enabled:
            return
        self._enabled.discard(name)
        # Invalidate before the write: a failed write must not leave a
        # valid key caching content the file never got.
        self._enabled_key_valid = False
        save_enabled_set(self._settings.paths.state_dir, self._enabled)

    def enabled(self) -> list[InferenceService]:
        """Enabled services in registration order. Used by dashboard + sidebar."""
        self._refresh_enabled_set()
        services = cast("dict[str, InferenceService]", self._instances)
        return [svc for name, svc in services.items() if name in self._enabled]

    def disabled(self) -> list[InferenceService]:
        """Disabled services in registration order. Used by the catalog page."""
        self._refresh_enabled_set()
        services = cast("dict[str, InferenceService]", self._instances)
        return [svc for name, svc in services.items() if name not in self._enabled]

    # --- rebuild (ADR-036) -----------------------------------------------

    def rebuild(self, name: str) -> InferenceService:
        """Re-construct ``name`` against current options. Refuses if running.

        Construct-first, swap-last: if the loader raises, the existing
        cached instance is left untouched and the exception propagates.
        The caller (``worker.rebuild_service`` / the ``configure``
        panel's Apply button) is responsible for stopping the service
        first; ``Apply & restart`` wraps this with stop + start.

        Python services (no YAML spec path) raise ``KeyError``; the
        configure panel doesn't render for them so this branch is
        unreachable in practice, but the type system surfaces the
        constraint.
        """
        spec_path = self._spec_paths.get(name)
        if spec_path is None:
            raise KeyError(
                f"cannot rebuild {name!r}: no declarative YAML spec path; "
                "Python services rebuild via their own lifecycle"
            )
        old = self._instances.get(name)
        # ``_instances`` is typed as ``dict[str, Plugin]`` but the service
        # registry only ever stores ``InferenceService`` instances; cast
        # so pyright sees ``is_running`` declared on the contract.
        old_svc = cast("InferenceService | None", old)
        if old_svc is not None and old_svc.is_running():
            raise RuntimeError(f"cannot rebuild {name!r} while running — stop the service first")
        from .utils.services import load_service_spec

        ctx = self._context_for_name(name)
        new_svc = load_service_spec(spec_path, ctx=ctx)
        self._instances[name] = new_svc
        # The slice the new instance was built from — recorded after the
        # swap, so a failed rebuild leaves the record matching the
        # surviving instance (ADR-057).
        self._option_inputs[name] = deepcopy(dict(ctx.options))
        # The rebuilt spec may no longer declare an auto-port marker (the
        # user pinned a fixed port instead) — release the stale record so
        # the range does not leak.
        self._port_allocator.reconcile(name, new_svc.declared_port_markers())
        if self._adopt_enabled:
            self._adopt_published_ports([new_svc])
        return new_svc

    # --- option resync (ADR-057) -------------------------------------------

    def options_drifted(self, name: str) -> bool:
        """Whether the service's on-disk options differ from the ones it was built from.

        The comparison is on the merged option slice. Its flat-file half
        is the re-resolved snapshot (ADR-057), *not* the one the instance
        was built from — that is deliberate: a hand-edited flat key has
        to register as drift, or the rebuild that would apply it would
        never happen.
        """
        recorded = self._option_inputs.get(name)
        if recorded is None:
            return False
        return recorded != self._settings.options_for("services", name)

    def refresh_options(self, name: str) -> InferenceService:
        """Re-construct ``name`` when its on-disk options changed.

        The sidecar is the authority for a service's options; the
        in-memory instance is a cache of it. A start is an operator-visible
        action, so it re-reads the disk and rebuilds when the two disagree
        (ADR-057).

        Python services have no declarative rebuild path (ADR-036) — they
        are returned unchanged; their own pages write the sidecar and update
        the instance in place.
        """
        svc = cast("InferenceService", self._instances[name])
        if name not in self._spec_paths:
            return svc
        try:
            drifted = self.options_drifted(name)
        except (OSError, TypeError, ValueError) as exc:
            raise RuntimeError(f"cannot apply the on-disk options for {name!r}: {exc}") from exc
        if not drifted:
            return svc
        return self.rebuild(name)


__all__ = ["ServiceRegistry", "SourceRegistry"]
