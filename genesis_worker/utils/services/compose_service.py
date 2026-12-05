"""Compose-backed ``DeclarativeServiceBase`` subclass.

Multi-container services use a ``docker-compose.yml`` (a plain string,
populated by the standard $placeholder mechanism at load time) instead of
a single ``docker run`` invocation. Lifecycle delegates to
``DockerComposeStack``; the install axis is one ``DockerImageInstall`` per
declared image (real registry versioning, GUI version pick).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import yaml

from ...contracts import (
    AcquireSession,
    ServiceCapabilities,
    ServiceCategory,
    ServiceContext,
    ServiceInstall,
    ServiceResourceEstimate,
    ServiceState,
    ServiceStatus,
    StartResult,
    StopResult,
)
from ..acquire import MultiInstallSession
from ..installables.docker_image import DockerImageInstall
from ..net import HealthProbe
from ..ports.markers import assert_no_markers, marker_name
from ..process import DockerContainer
from ..process.docker import ContainerPortBinding, container_port_bindings
from .base import DeclarativeServiceBase, DeclarativeServiceConfig
from .compose_stack import DockerComposeStack
from .env_file import write_env_file

_IMAGE_RE = re.compile(r"^\s*image:\s*['\"]?([^'\"\s]+)['\"]?", re.MULTILINE)

# The name of a container's environment variable. Docker accepts a wider
# set, but every credential variable a client reads is upper-case, and a
# lower-case name is a silent failure: the client never looks for it.
_ENV_VAR_NAME_PATTERN = r"[A-Z_][A-Z0-9_]*"
_ENV_VAR_NAME_RE = re.compile(rf"^{_ENV_VAR_NAME_PATTERN}$")


def _assert_env_var_names(body: str, where: str) -> None:
    """Raise when a rendered environment variable has an invalid name.

    A compose template may name a variable through a ``$options.X``
    placeholder, so the name is operator input. An empty or malformed
    name is a spec error: the container would come up without the
    variable it needs, and the failure surfaces far from its cause.

    Best effort: a body that does not parse is left alone — compose
    reports it, and the guard must not add a failure mode.
    """
    try:
        document = yaml.safe_load(body)
    except yaml.YAMLError:
        return
    if not isinstance(document, dict):
        return
    services = document.get("services")
    if not isinstance(services, dict):
        return
    for service in services.values():
        if not isinstance(service, dict):
            continue
        environment = service.get("environment")
        if not isinstance(environment, dict):
            continue
        for name in environment:
            if not name:
                raise ValueError(
                    f"{where}: the rendered compose file declares an environment variable "
                    "with an empty name — the option that names it is empty; set it to the "
                    "variable name the container's client reads"
                )
            if _ENV_VAR_NAME_RE.match(name) is None:
                raise ValueError(
                    f"{where}: the rendered compose file declares the environment variable "
                    f"{name!r} — an environment variable name must match {_ENV_VAR_NAME_PATTERN}"
                )


def _bind_mount_sources(compose_file: Path) -> list[str]:
    """The host paths the rendered compose file bind-mounts.

    A named volume (``db-data:/var/lib/postgresql/data``) is not a
    host path, and a relative or ``${...}``-interpolated source is not
    one the worker can own — both are skipped. Everything else is an
    absolute host path the daemon would create as root.
    """
    try:
        document = yaml.safe_load(compose_file.read_text())
    except (OSError, yaml.YAMLError):
        return []
    if not isinstance(document, dict):
        return []
    services = document.get("services")
    if not isinstance(services, dict):
        return []
    out: list[str] = []
    for spec in services.values():
        if not isinstance(spec, dict):
            continue
        volumes = spec.get("volumes")
        if not isinstance(volumes, list):
            continue
        for entry in volumes:
            source = _bind_mount_source(entry)
            if source and source not in out:
                out.append(source)
    return out


def _bind_mount_source(entry: Any) -> str:
    """The host path of one compose ``volumes:`` entry, or an empty string."""
    if isinstance(entry, str):
        # ``src:dst[:ro]`` — a named volume has no leading slash.
        parts = entry.split(":")
        if len(parts) < 2:
            return ""
        source = parts[0]
    elif isinstance(entry, dict):
        if entry.get("type") != "bind":
            return ""
        source = str(entry.get("source", ""))
    else:
        return ""
    if not source.startswith("/") or "$" in source:
        return ""
    return source


def _split_ports_entry(entry: str) -> tuple[str, int] | None:
    """(host_port, container_port) of a compose ``ports:`` entry, or ``None``.

    Docker's port spec is ``[HOST_IP:][HOST:]CONTAINER[/PROTOCOL]`` — the
    container port is always last, the host port is the field before it. An
    entry with only a container port publishes no host port at all, so there
    is nothing to observe.
    """
    text = entry.strip()
    if text.startswith("["):  # bracketed IPv6 host address
        close = text.find("]")
        if close == -1 or not text[close + 1 :].startswith(":"):
            return None
        text = text[close + 2 :]
    parts = text.split(":")
    if len(parts) < 2:
        return None
    host_port, container_port = parts[-2], parts[-1]
    container_port = container_port.split("/")[0]
    if not container_port.isdigit():
        return None
    return host_port, int(container_port)


@dataclass(frozen=True)
class ComposeImage:
    """One image in a compose stack (framework-level, not a user option).

    ``repo`` is the pull reference (registry path — ``rommapp/romm`` for
    Docker Hub, ``ghcr.io/org/img`` for GHCR). ``default_tag`` is the tag
    used when the user has not picked a version; a recorded selection
    (see ``DockerImageInstall``) wins at render time. Image identity is
    owned by the framework, so it is NOT exposed in the options panel —
    that surface is reserved for app-tunable settings.
    """

    name: str
    repo: str
    default_tag: str = "latest"


@dataclass(frozen=True)
class ComposeServiceConfig(DeclarativeServiceConfig):
    """Per-service compose config. Add identity / capabilities / options_model in caller."""

    category: ServiceCategory = ServiceCategory.OTHER
    compose_template: str = ""
    compose_version: str = "3.8"
    listen_host: str = "0.0.0.0"
    listen_port: int | str = 0
    health_probe_path: str = "/"
    # The container's environment — the same meaning the docker kind gives
    # ``extra_env`` (ADR-053). For the compose kind it reaches the
    # container through the framework-managed env file (``env_file``).
    extra_env: dict[str, str] = field(default_factory=dict)
    # The user's ``extra_env`` option map, as configured.
    user_env: dict[str, str] = field(default_factory=dict)
    # The ``docker compose`` process environment — the template's
    # interpolation source (``$VAR`` in the compose file).
    compose_env: dict[str, Any] = field(default_factory=dict)
    # Host path of the framework-managed env file.
    env_file: Path | None = None
    extra_volumes: dict[str, Any] = field(default_factory=dict)
    pre_start_hooks: tuple[dict, ...] = ()
    data_dir_subpath: str | None = "data"
    # Every image the compose stack uses. Each gets its own
    # DockerImageInstall (real registry versioning, GUI version pick).
    # Rule: if it's in the template, it's declared here.
    images: tuple[ComposeImage, ...] = ()


# --- service ---------------------------------------------------------------


class ComposeService(DeclarativeServiceBase[ComposeServiceConfig]):
    """Declarative service that runs as a docker compose stack.

    Lifecycle delegates to ``DockerComposeStack``. ``is_available()``
    is True when every image referenced in the compose template is
    present locally. ``start()`` writes the resolved template to
    ``docker-compose.yml``, then runs ``docker compose up -d``.

    Install axis: one ``DockerImageInstall`` per declared image (each with
    real registry versioning). Every image in the template is declared in
    the YAML, so a full install leaves nothing missing.
    """

    def __init__(self, ctx: ServiceContext, *, config: ComposeServiceConfig) -> None:
        super().__init__(ctx, config=config)
        if config.data_dir_subpath:
            self._data_dir = ctx.data_dir / config.data_dir_subpath
        else:
            self._data_dir = ctx.data_dir
        self._compose_dir = ctx.state_dir / "compose"
        self._project_name = f"{config.name}-stack"
        self._stack = DockerComposeStack(self._compose_dir, self._project_name)
        self._installables: list[ServiceInstall] = [
            DockerImageInstall(
                image_repo=img.repo,
                image_tag=img.default_tag,
                cache_dir=ctx.cache_dir,
                state_dir=ctx.state_dir / "install" / img.name,
                name=f"{config.name}:{img.name}",
                source_url=None,
                secrets=ctx.secrets,
            )
            for img in config.images
        ]
        self._puid = os.getuid()
        self._pgid = os.getgid()

    # --- introspection ----------------------------------------------------

    @property
    def has_image_page(self) -> bool:
        return True

    @property
    def compose_dir(self) -> Path:
        return self._compose_dir

    @property
    def listen_address(self) -> str | None:
        """The bind address, or ``None`` when the port is not known yet."""
        port = self.effective_host_port()
        if port is None:
            return None
        return f"{self.config.listen_host}:{port}"

    def own_container_names(self) -> tuple[str, ...]:
        # Compose labels every container of a stack with its project name.
        return (self._project_name,)

    def published_host_ports(
        self, bindings: Sequence[ContainerPortBinding] | None = None
    ) -> Mapping[str, int]:
        """The host ports this stack already publishes, per use site.

        The marker-to-container-port mapping lives in the template text, so
        the template is parsed; the container port is then looked up in the
        project's running containers (ADR-045).
        """
        snapshot = container_port_bindings() if bindings is None else bindings
        own = [b for b in snapshot if b.compose_project == self._project_name and b.running]
        if not own:
            return {}
        ports: dict[int, int] = {}
        for binding in own:
            ports.update(binding.port_map)
        published: dict[str, int] = {}
        for marker, container_port in self._template_marker_container_ports().items():
            host = ports.get(container_port)
            if host is not None:
                published[marker] = host
        return published

    def _template_marker_container_ports(self) -> Mapping[str, int]:
        """Marker name -> container port, read from the template's ``ports:``.

        Best-effort and total: anything the parse cannot read yields no
        observation, never a wrong one.
        """
        try:
            doc = yaml.safe_load(self.config.compose_template)
        except yaml.YAMLError:
            return {}
        if not isinstance(doc, dict):
            return {}
        services = doc.get("services")
        if not isinstance(services, dict):
            return {}
        out: dict[str, int] = {}
        for spec in services.values():
            if not isinstance(spec, dict):
                continue
            entries = spec.get("ports")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, str):
                    continue
                parsed = _split_ports_entry(entry)
                if parsed is None:
                    continue
                host_port, container_port = parsed
                name = marker_name(host_port)
                if name is None:
                    continue
                out.setdefault(name, container_port)
        return out

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def ui_panels(self) -> tuple[str, ...]:
        base_default = ("service_info", "container_info", "log_tail")
        yaml_extras = tuple(p for p in self.config.ui_pages if p not in base_default)
        non_configure_yaml = tuple(p for p in yaml_extras if p != "configure")
        auto_configure = ("configure",) if self.config.option_specs else ()
        return ("service_info", *non_configure_yaml, *base_default[1:], *auto_configure)

    # --- contract overrides -----------------------------------------------

    def capabilities(self) -> ServiceCapabilities:
        return self.config.capabilities

    def resource_estimate(self) -> ServiceResourceEstimate:
        return self.config.resource_estimate

    @property
    def category(self) -> ServiceCategory:
        return self.config.category

    @property
    def description(self) -> str:
        return self.config.description

    def _image_refs(self) -> dict[str, str]:
        """Effective ``$images.<name>`` refs: recorded selection wins over ``default_tag``."""
        return {
            img.name: f"{img.repo}:{installable.installed_version() or img.default_tag}"
            for img, installable in zip(self.config.images, self._installables, strict=True)
        }

    def _rendered_template(self, ports: Callable[[str], int] | None = None) -> str:
        """The compose template with ``$images.<name>`` at its effective ref.

        Same placeholder engine as the load-time pass, supplied with the
        image refs — the only thing that can't be known at load time is
        the user's recorded version selection (the installables are
        constructed in ``__init__``).

        ``ports`` materialises the ``$auto_port.<name>`` markers (ADR-043).
        It is only supplied on the start path: rendering the template to
        read its image list must not allocate a port.
        """
        from .loader import resolve_placeholders

        ctx = self._ctx
        return resolve_placeholders(
            self.config.compose_template, ctx, {}, None, images=self._image_refs(), ports=ports
        )

    def _stack_images(self) -> list[str]:
        """Every image in the template, at its effective ref."""
        return _IMAGE_RE.findall(self._rendered_template())

    def is_available(self) -> bool:
        return all(DockerContainer.image_present(img) for img in self._stack_images())

    def is_running(self) -> bool:
        return self._stack.is_running()

    def runtime_endpoint(self) -> str | None:
        return None

    def web_ui_endpoint(self) -> str | None:
        if not self.is_running():
            return None
        port = self.effective_host_port()
        if port is None:
            return None
        path = self.config.health_probe_path or "/"
        if not path.startswith("/"):
            path = "/" + path
        return f"http://{self.public_host()}:{port}{path}"

    def tail_log(self, n_bytes: int = 8192) -> str:
        tail_lines = max(50, n_bytes // 80)
        return self._stack.logs(tail_lines=tail_lines)

    def _ensure_volume_dirs(self) -> None:
        """Pre-create the spec's top-level ``volumes:`` block as the host user.

        Same rule as the bind mounts below: create what is missing, never
        touch what exists (ADR-050 §9).
        """
        for host_path_str in self.config.extra_volumes.values():
            host_path = Path(str(host_path_str))
            if host_path.exists() or host_path.is_symlink():
                continue
            try:
                host_path.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
            try:
                os.chown(host_path, self._puid, self._pgid)
            except OSError:
                pass

    def _ensure_bind_mount_dirs(self, compose_file: Path) -> None:
        """Pre-create the rendered compose file's bind-mount sources.

        Without this, ``docker compose up`` creates every missing
        bind-mount source as **root** — and the host user is then unable
        to read (or remove) what the container writes there. The worker
        creates the same directories instead, as the host user.

        The rule is *create what is missing, never touch what exists*:
        an existing directory keeps its owner and mode, so the
        ``ensure_writable_dir`` hook still decides the mode for the
        images that need a foreign uid.
        """
        for source in _bind_mount_sources(compose_file):
            path = Path(source)
            if path.exists() or path.is_symlink():
                continue
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError:
                # The daemon would have created it as root; the worker
                # cannot do better here, and the run continues.
                continue

    def _render_compose_file(self, ports: Callable[[str], int] | None = None) -> Path:
        """Write the compose file to disk.

        The loader substituted every ``$placeholder`` at load time, except
        the image markers (``$images.<name>``), which are resolved here
        with the effective ref — recorded selection wins over default_tag —
        and the auto-port markers (``$auto_port.<name>``), which are
        resolved here with the allocator's port (ADR-043).

        Mode 0600: the rendered file can carry credentials (the ingress
        proxy's DNS token, a database password), so it is not world
        readable.

        A rendered environment variable with an invalid name is refused
        before the file is written — the container would come up without
        the variable it needs.
        """
        body = self._rendered_template(ports)
        assert_no_markers(body, f"{self.name} compose template")
        _assert_env_var_names(body, self.name)
        self._compose_dir.mkdir(parents=True, exist_ok=True)
        path = self._compose_dir / "docker-compose.yml"
        path.write_text(body)
        path.chmod(0o600)
        return path

    def _write_env_file(self) -> None:
        """Write the user's env map to the framework-managed env file.

        The compose template references the file with ``env_file:``, so
        every variable the user configured reaches the container — the
        long tail of upstream env vars, without a spec edit per variable.
        """
        if self.config.env_file is None:
            return
        write_env_file(self.config.env_file, self.config.extra_env)

    def _compose_process_env(self) -> dict[str, str]:
        """The ``docker compose`` process environment (interpolation source)."""
        return {k: str(v) for k, v in self.config.compose_env.items()}

    def start(self) -> StartResult:
        self._ensure_volume_dirs()

        if self.config.pre_start_hooks:
            from .hooks import PreStartHookContext
            from .hooks import run as run_hooks

            run_hooks(
                list(self.config.pre_start_hooks),
                PreStartHookContext(
                    service=self,
                    state_dir=self._ctx.state_dir,
                    data_dir=self._ctx.data_dir,
                ),
            )

        # The env file the template points at must exist before compose
        # reads the file — ``up`` fails on a missing one.
        self._write_env_file()

        # Render with the effective tags and the allocated ports, then pull
        # anything missing. When an image is absent, a full ``docker
        # compose pull`` makes start() self-sufficient: it fetches every
        # declared image at its rendered tag (idempotent — present images
        # are skipped), so a fresh install never hits a half-pulled stack.
        # The UI install axis still records version selections; this just
        # guarantees the whole stack exists before ``up``.
        #
        # The pull is skipped when every rendered image is already present
        # locally: ``docker compose up -d`` pulls only what is missing, and
        # a stop-all / restart-all cycle must not re-check the registry for
        # every stack on the node (ADR-050).
        compose_file = self._render_compose_file(ports=self.port_binder().resolver())

        # The bind-mount targets are created by the worker, as the host
        # user — the daemon would create them as root (ADR-050 §9).
        self._ensure_bind_mount_dirs(compose_file)

        if not all(DockerContainer.image_present(img) for img in self._stack_images()):
            pull = self._stack.pull()
            if not pull.ok:
                return pull

        return self._stack.up(env=self._compose_process_env())

    def stop(self) -> StopResult:
        return self._stack.down()

    def status(self) -> ServiceStatus:
        port = self.effective_host_port()
        endpoint = (
            None
            if port is None
            else f"http://{HealthProbe.resolve_connect_host(self.config.listen_host)}:{port}/"
        )
        if not self._stack.is_running():
            return ServiceStatus(state=ServiceState.STOPPED, endpoint=endpoint)
        if port is None:
            return ServiceStatus(
                state=ServiceState.STARTING,
                endpoint=endpoint,
                message=self.unrecorded_port_message(),
            )
        probe = HealthProbe(
            self.config.listen_host,
            port,
            probe_path=self.config.health_probe_path,
        )
        if probe.probe():
            return ServiceStatus(state=ServiceState.RUNNING, endpoint=endpoint)
        return ServiceStatus(state=ServiceState.STARTING, endpoint=endpoint)

    def wait_ready(self, timeout_s: float) -> bool:
        port = self.effective_host_port()
        if port is None:
            return False
        return HealthProbe(
            self.config.listen_host,
            port,
            probe_path=self.config.health_probe_path,
        ).wait_ready(timeout_s)

    # --- install axis -----------------------------------------------------

    def _installs(self) -> list[ServiceInstall]:
        return cast("list[ServiceInstall]", self._installables)

    def service_install(self) -> AcquireSession | None:
        """Install every image the stack needs (ADR-049).

        The composite session skips the images already present, so a
        partial install resumes instead of starting over.
        """
        return MultiInstallSession(self._installables, label=self.display_name)

    def missing_installables(self) -> list[ServiceInstall]:
        """The images whose effective ref is absent locally.

        Derived from the same refs ``is_available()`` checks, so the
        missing list and the availability check never disagree.
        """
        return [installable for installable in self._installables if not installable.is_present()]


__all__ = [
    "ComposeImage",
    "ComposeService",
    "ComposeServiceConfig",
]
