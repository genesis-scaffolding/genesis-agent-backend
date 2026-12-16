"""Parallel to ``test_plugin_boundary.py`` for YAML-declared services.

The plugin boundary test walks ``*.py`` files only — YAML files are
invisible to it. This test is the corresponding gate for YAML-declared
services: each ``services/_declarative/*.yaml`` must parse, construct
against a fake ``ServiceContext``, and expose the identity /
capability / auth surface that the framework relies on.

Phase 2 ships an empty ``services/_declarative/`` (marker package).
Phase 3 adds the built-in YAMLs (``crawl4ai``, ``sillytavern``); this
test expands to assert they construct correctly and are discoverable
through :class:`ServiceRegistry`.

No docker is involved — the loader constructs the service object
without starting the container.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import cast

import pytest
import yaml

from genesis_worker.contracts import (
    ServiceCapabilities,
    ServiceCategory,
    ServiceResourceEstimate,
    StartResult,
)
from genesis_worker.contracts.host import HostInfo
from genesis_worker.registries import ServiceRegistry
from genesis_worker.sources.huggingface import HuggingFaceSource
from genesis_worker.tests._factories import service_ctx, source_ctx
from genesis_worker.utils.services import (
    ComposeService,
    DockerService,
    load_service_spec,
)
from genesis_worker.utils.services.compose_stack import DockerComposeStack
from genesis_worker.utils.services.hooks import PreStartHookContext, registered_kinds
from genesis_worker.utils.services.hooks import run as run_hooks

_DECLARATIVE_DIR = Path(__file__).resolve().parent.parent / "services" / "_declarative"


def test_declarative_dir_exists() -> None:
    """Phase 2 puts an ``__init__.py`` marker here so ``importlib.resources`` resolves it."""
    assert _DECLARATIVE_DIR.is_dir()
    assert (_DECLARATIVE_DIR / "__init__.py").is_file()


def test_declarative_marker_init_is_empty() -> None:
    """The marker must not import anything -- it's a Python module, not a plugin.

    Mirrors the contract ``test_plugin_boundary.py`` enforces for every
    ``__init__.py`` under ``services/``.
    """
    import ast

    init_text = (_DECLARATIVE_DIR / "__init__.py").read_text()
    tree = ast.parse(init_text)
    imports = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    assert imports == [], (
        f"services/_declarative/__init__.py must have no imports; found: {ast.dump(tree)}"
    )


def test_declarative_dir_has_no_python_modules_other_than_init() -> None:
    """Anything else under ``services/_declarative/`` would be a module the plugin
    boundary test walks. We want zero non-init modules so the boundary test passes
    without surprises; YAMLs are invisible to it.
    """
    found = [p for p in _DECLARATIVE_DIR.glob("*.py") if p.name != "__init__.py"]
    assert found == [], f"unexpected python modules: {found}"


# --- built-in YAMLs construct ----------------------------------------------


_BUILT_IN_SPECS = (
    "actualbudget.yaml",
    "bifrost.yaml",
    "crawl4ai.yaml",
    "dashboard.yaml",
    "freshrss.yaml",
    "immich.yaml",
    "kavita.yaml",
    "metube.yaml",
    "navidrome.yaml",
    "jellyfin.yaml",
    "ntfy.yaml",
    "paperless.yaml",
    "photoprism.yaml",
    "prometheus.yaml",
    "romm.yaml",
    "sillytavern.yaml",
    "speaches.yaml",
    "tidarr.yaml",
    "traefik.yaml",
    "vaultwarden.yaml",
)

# Compose-kind specs (they publish several ports and are tested separately)
_COMPOSE_SPECS = ("immich.yaml", "paperless.yaml", "romm.yaml", "traefik.yaml")

# Docker-kind specs only (excludes compose services like romm.yaml)
_DOCKER_SPECS = tuple(s for s in _BUILT_IN_SPECS if s not in _COMPOSE_SPECS)


def _load_spec(name: str, tmp_path: Path) -> DockerService:
    """Parse + construct one built-in YAML spec against a hermetic context.

    Returns DockerService for all docker-kind specs. Compose services should
    be loaded via load_service_spec directly.
    """
    path = _DECLARATIVE_DIR / name
    assert path.is_file(), f"missing built-in spec: {path}"
    svc = load_service_spec(path, ctx=service_ctx(tmp_path, name=path.stem))
    assert isinstance(svc, DockerService)
    return svc


@pytest.mark.parametrize("spec_name", [s for s in _BUILT_IN_SPECS if s not in _COMPOSE_SPECS])
def test_built_in_spec_parses_and_constructs(spec_name: str, tmp_path: Path) -> None:
    """Every built-in YAML must parse + construct via the framework loader."""
    svc = _load_spec(spec_name, tmp_path)
    assert isinstance(svc, DockerService), f"{spec_name}: expected DockerService"


@pytest.mark.parametrize("spec_name", _DOCKER_SPECS)
def test_built_in_spec_identity(spec_name: str, tmp_path: Path) -> None:
    """``name`` / ``display_name`` / ``category`` / ``description`` come from the YAML."""
    svc = _load_spec(spec_name, tmp_path)
    assert svc.name == Path(spec_name).stem
    assert svc.display_name, f"{spec_name}: display_name is empty"
    assert isinstance(svc.category, ServiceCategory), f"{spec_name}: bad category"
    assert isinstance(svc.description, str) and svc.description, (
        f"{spec_name}: description is empty"
    )


@pytest.mark.parametrize("spec_name", _DOCKER_SPECS)
def test_built_in_spec_capabilities_and_resource(spec_name: str, tmp_path: Path) -> None:
    """Capabilities + resource estimate come from the YAML, not hard-coded defaults."""
    svc = _load_spec(spec_name, tmp_path)
    caps = svc.capabilities()
    assert isinstance(caps, ServiceCapabilities)
    # Every built-in ships as docker-with-web-UI + installable.
    assert caps.has_web_ui is True
    assert caps.can_install is True
    # crawl4ai + sillytavern don't serve LLMs; bifrost does (LLM gateway).
    if spec_name == "bifrost.yaml":
        assert caps.can_serve_llm is True
    else:
        assert caps.can_serve_llm is False
    resource = svc.resource_estimate()
    assert isinstance(resource, ServiceResourceEstimate)
    # Most built-ins have no GPU requirement; speaches runs the speech
    # models on it.
    if spec_name == "speaches.yaml":
        assert resource.vram_bytes_typical == 4_000_000_000
        assert resource.vram_bytes_min == 1_000_000_000
    else:
        assert resource.vram_bytes_typical == 0
        assert resource.vram_bytes_min == 0


@pytest.mark.parametrize("spec_name", _DOCKER_SPECS)
def test_built_in_spec_is_available_reflects_image_present(
    spec_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The YAML loader must preserve the base ``is_available()`` contract.

    Python-defined DockerService subclasses get this test in
    ``test_docker_service_base``; we run it again here against
    ``load_service_spec`` to make sure the YAML→DockerService path
    doesn't break the same wiring.
    """
    monkeypatch.setattr(
        "genesis_worker.utils.services.docker_service.DockerContainer.image_present",
        staticmethod(lambda image: True),
    )
    monkeypatch.setattr(
        "genesis_worker.utils.process.docker.DockerContainer.image_present",
        staticmethod(lambda image: True),
    )
    assert _load_spec(spec_name, tmp_path).is_available() is True

    monkeypatch.setattr(
        "genesis_worker.utils.services.docker_service.DockerContainer.image_present",
        staticmethod(lambda image: False),
    )
    monkeypatch.setattr(
        "genesis_worker.utils.process.docker.DockerContainer.image_present",
        staticmethod(lambda image: False),
    )
    assert _load_spec(spec_name, tmp_path).is_available() is False


@pytest.mark.parametrize("spec_name", _DOCKER_SPECS)
def test_built_in_spec_pre_start_hooks_are_well_formed(spec_name: str, tmp_path: Path) -> None:
    """Every pre-start hook entry names a registered kind and an absolute target.

    The spec matrix: a YAML hook typo must fail at load time (unknown
    kind) or at least be caught by this gate, not at container start.
    Entries carry no ``None`` values — the loader strips them, so a
    handler's ``entry.get("key", default)`` sees its own default.
    """
    svc = _load_spec(spec_name, tmp_path)
    kinds = set(registered_kinds())
    for entry in svc.config.pre_start_hooks:
        assert entry["kind"] in kinds, f"{spec_name}: unknown hook kind {entry['kind']!r}"
        target = entry.get("target")
        assert isinstance(target, str) and target, (
            f"{spec_name}: hook {entry['kind']} has no target"
        )
        assert Path(target).is_absolute(), f"{spec_name}: hook target {target!r} is not absolute"
        assert None not in entry.values(), f"{spec_name}: hook entry carries a None value: {entry}"
        if entry["kind"] == "materialize_orchestrator_config":
            assert entry.get("format", "json") in ("json", "yaml")
            key = entry.get("key")
            assert key is None or (isinstance(key, str) and key), (
                f"{spec_name}: bad hook key {key!r}"
            )


# --- bifrost-specific -----------------------------------------------------


def test_bifrost_identity(tmp_path: Path) -> None:
    """Bifrost's identity / category / description match the spec's surface."""
    svc = _load_spec("bifrost.yaml", tmp_path)
    assert svc.name == "bifrost"
    assert svc.display_name == "Bifrost"
    assert svc.category.value == "llm"
    assert (
        svc.config.listen_port == 8090
    )  # host-side mapping, off llama-swap (8080) and worker API (9090)
    assert svc.config.internal_port == 8080  # bifrost's actual server port (default)
    assert svc.image_ref == "maximhq/bifrost:latest"


def test_photoprism_identity(tmp_path: Path) -> None:
    """PhotoPrism's identity / volumes / security_opts / options match the spec."""
    ctx = service_ctx(tmp_path, name="photoprism")
    svc = load_service_spec(_DECLARATIVE_DIR / "photoprism.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.name == "photoprism"
    assert svc.display_name == "PhotoPrism"
    assert svc.category.value == "media"
    # ``listen_port`` resolves from ``$options.listen_port`` (default 2342).
    assert svc.config.listen_port == 2342
    assert svc.config.internal_port == 2342
    assert svc.image_ref == "photoprism/photoprism:latest"
    assert svc.config.security_opts == ["seccomp=unconfined", "apparmor=unconfined"]
    volumes = svc.config.extra_volumes
    # ADR-037: ``originals`` is a ``$options.pictures_dir`` reference
    # whose default is ``$media_vault_path``. The substitution produces
    # the resolved media vault path — no more ``..`` hack.
    originals_host = volumes["/photoprism/originals"]
    assert originals_host == str(ctx.media_vault_path), (
        f"expected media_vault path, got {originals_host}"
    )
    assert "/photoprism/storage" in volumes
    # Typed knobs land on the options instance with their declared defaults.
    # The options model is built dynamically from the YAML's ``options:``
    # block, so pyright sees ``BaseModel`` and can't resolve the named
    # fields. The ``# type: ignore[attr-defined]`` markers are scoped
    # to this assertion block.
    assert svc.options.listen_port == 2342  # type: ignore[attr-defined]
    assert svc.options.upload_nsfw is True  # type: ignore[attr-defined]
    assert svc.options.extra_env == {}  # type: ignore[attr-defined]
    assert svc.options.extra_mounts == {}  # type: ignore[attr-defined]
    # Admin password defaults to a non-empty placeholder so a fresh
    # install creates the admin user out of the box. An empty
    # password would skip admin auto-creation (photoprism's behaviour
    # — see PHOTOPRISM_ADMIN_PASSWORD upstream docs). Operators can
    # still clear the field via the configure panel if they want to
    # skip the admin account; the YAML default just guarantees a
    # working first-launch.
    assert svc.options.admin_password == "insecure"  # type: ignore[attr-defined]
    assert svc.config.extra_env["PHOTOPRISM_ADMIN_PASSWORD"] == "insecure"
    # Bool env values get stringified to ``true`` / ``false`` for docker.
    assert svc.config.extra_env["PHOTOPRISM_UPLOAD_NSFW"] == "true"
    # ``option_specs`` carries the YAML UI metadata for the configure panel.
    assert svc.config.option_specs["listen_port"].ui_label == "Web UI port"
    assert svc.config.option_specs["listen_port"].ui_group == "Network"
    # ``configure`` panel is auto-included for any service with options
    # (ADR-036); photoprism declares six, so the panel renders.
    assert "configure" in svc.ui_panels


# --- crawl4ai-specific ----------------------------------------------------


def test_crawl4ai_identity(tmp_path: Path) -> None:
    """Crawl4AI's identity / category / description match the ADR's surface."""
    svc = _load_spec("crawl4ai.yaml", tmp_path)
    assert svc.name == "crawl4ai"
    assert svc.display_name == "Crawl4AI"
    assert svc.category == ServiceCategory.CRAWLER
    assert svc.description == "Web crawler + dashboard"


def test_crawl4ai_image_and_container(tmp_path: Path) -> None:
    """Image ref + container name + listen port match the upstream defaults."""
    svc = _load_spec("crawl4ai.yaml", tmp_path)
    assert svc.image_ref == "unclecode/crawl4ai:latest"
    assert svc.container_name == "crawl4ai"
    assert svc.listen_address == "0.0.0.0:11235"


def test_crawl4ai_auth_token_callable_when_no_file(tmp_path: Path) -> None:
    """``auth_token()`` is callable and returns ``None`` until the pre-start hook runs.

    The ``ensure_persistent_token`` hook fires inside ``start()`` — the
    YAML's pre-start hooks fire there, not at construction time. So at
    construction, no token file exists yet, ``jwt_enabled`` is False
    (default), and the token machinery reports None. ``start()`` would
    generate and persist one, but we don't run docker here.
    """
    svc = _load_spec("crawl4ai.yaml", tmp_path)
    assert callable(svc.auth_token)
    assert callable(svc.auth_enabled)
    assert svc.auth_token() is None
    assert svc.auth_enabled() is False


def test_crawl4ai_auth_disabled_when_jwt_enabled(tmp_path: Path) -> None:
    """``jwt_enabled: true`` short-circuits the token machinery."""
    ctx = service_ctx(tmp_path, name="crawl4ai", options={"jwt_enabled": True})
    svc = _load_spec("crawl4ai.yaml", tmp_path)
    # ``ctx.options`` is the input; ``_load_spec`` rebuilds the context from
    # the hermetic tmp_path, so re-bind via a fresh load with this ctx.
    svc = load_service_spec(_DECLARATIVE_DIR / "crawl4ai.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.auth_token() is None
    assert svc.auth_enabled() is True


def test_crawl4ai_ui_panels_include_auth_token(tmp_path: Path) -> None:
    """The crawl4ai spec opts in to the ``auth_token`` panel; the framework honours it."""
    svc = _load_spec("crawl4ai.yaml", tmp_path)
    assert "auth_token" in svc.ui_panels
    assert "container_info" in svc.ui_panels
    assert "log_tail" in svc.ui_panels


def test_crawl4ai_generated_token_is_64_hex(tmp_path: Path) -> None:
    """The token generator the YAML references produces a 64-char hex string.

    The YAML's pre-start hook uses ``random_hex_32`` (registered in
    ``utils/services/hooks.py``). We invoke the same generator here
    because the YAML file's contract is that token format.
    """
    from genesis_worker.utils.services.ensure_persistent_file import random_hex_32

    token = random_hex_32()
    assert len(token) == 64
    assert re.fullmatch(r"[0-9a-f]{64}", token), f"token is not 64 hex chars: {token!r}"


# --- sillytavern-specific -------------------------------------------------


def test_sillytavern_identity(tmp_path: Path) -> None:
    """SillyTavern's identity / category / description match the ADR's surface."""
    svc = _load_spec("sillytavern.yaml", tmp_path)
    assert svc.name == "sillytavern"
    assert svc.display_name == "SillyTavern"
    assert svc.category == ServiceCategory.CHAT
    assert svc.description == "LLM chat front-end"


def test_sillytavern_image_and_container(tmp_path: Path) -> None:
    """Image ref + container name + listen port match the upstream defaults."""
    svc = _load_spec("sillytavern.yaml", tmp_path)
    assert svc.image_ref == "ghcr.io/sillytavern/sillytavern:release"
    assert svc.container_name == "sillytavern"
    assert svc.listen_address == "0.0.0.0:8000"


def test_sillytavern_has_no_auth_block(tmp_path: Path) -> None:
    """SillyTavern has no ``auth:`` block — the auth-token panel must not render.

    The framework's auth_token panel reads ``svc.auth_token()`` /
    ``svc.auth_enabled()``; with no AuthConfig, the DockerService base
    reports ``None`` / ``False`` so the panel renders "no token yet"
    rather than the JWT/token UX. The service nonetheless inherits
    ``auth_token`` / ``auth_enabled`` methods from ``DockerService``
    (defined there for every service), but they are inert.
    """
    svc = _load_spec("sillytavern.yaml", tmp_path)
    assert svc.config.auth is None
    assert svc.auth_token() is None
    assert svc.auth_enabled() is False
    # The YAML's ``ui.status_panels`` does NOT include ``auth_token`` —
    # the framework just won't render it.
    assert "auth_token" not in svc.ui_panels


def test_sillytavern_pre_start_hooks_seeded(tmp_path: Path) -> None:
    """SillyTavern seeds the whitelist hook on its config (no start call needed).

    The loader resolves ``$data_dir/config/config.yaml`` to an
    absolute path against ``ctx.data_dir`` at construction time, so
    the hook entry the runtime sees is already concrete.
    """
    svc = _load_spec("sillytavern.yaml", tmp_path)
    hooks = list(svc.config.pre_start_hooks)
    assert len(hooks) == 1
    assert hooks[0]["kind"] == "seed_yaml_whitelist"
    assert hooks[0]["key"] == "whitelist"
    assert "100.64.0.0/10" in hooks[0]["extras"]
    assert hooks[0]["disable_docker_hosts"] is True
    expected_target = str(tmp_path / "data" / "config" / "config.yaml")
    assert hooks[0]["target"] == expected_target


def test_bifrost_pre_start_hooks_includes_materialize_orchestrator_config(
    tmp_path: Path,
) -> None:
    """bifrost declares the orchestrator-config materialisation hook (ADR-038).

    The hook writes ``ctx.service._pending_orchestrator_config`` to the
    bind-mounted ``/app/data`` volume target — the orchestrator's body
    is what bifrost reads on container start. The loader resolves the
    ``$data_dir/data/config.json`` placeholder at construction time.
    """
    svc = _load_spec("bifrost.yaml", tmp_path)
    hooks = list(svc.config.pre_start_hooks)
    materialise = [h for h in hooks if h["kind"] == "materialize_orchestrator_config"]
    assert len(materialise) == 1
    expected_target = str(tmp_path / "data" / "data" / "config.json")
    assert materialise[0]["target"] == expected_target


def test_bifrost_setup_token_block(tmp_path: Path) -> None:
    """The auth block declares bifrost's setup token (ADR-052).

    The block owns the ``BIFROST_SETUP_TOKEN`` env var — the YAML does
    not declare it in ``env:`` as well.
    """
    ctx = service_ctx(tmp_path, name="bifrost")
    svc = load_service_spec(_DECLARATIVE_DIR / "bifrost.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    auth = svc.config.auth
    assert auth is not None
    assert auth.token_env_var == "BIFROST_SETUP_TOKEN"
    assert auth.token_file == ctx.state_dir / "setup_token"
    assert auth.token_file_mode == 0o600
    assert auth.token_generator == "random_hex_32"
    assert auth.fallback is None
    assert auth.label == "Setup token"
    assert "Setup token" in auth.usage


def test_bifrost_setup_token_is_persistent_and_private(tmp_path: Path) -> None:
    """The setup token is generated once, kept at 0600, and reused on the next start."""
    ctx = service_ctx(tmp_path, name="bifrost")
    svc = load_service_spec(_DECLARATIVE_DIR / "bifrost.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    hooks = list(svc.config.pre_start_hooks)
    token_hooks = [h for h in hooks if h["kind"] == "ensure_persistent_token"]
    assert len(token_hooks) == 1
    assert token_hooks[0]["target"] == str(ctx.state_dir / "setup_token")
    assert token_hooks[0]["mode"] == "0o600"

    hook_ctx = PreStartHookContext(service=svc, state_dir=ctx.state_dir, data_dir=ctx.data_dir)
    run_hooks(hooks, hook_ctx)
    token_file = ctx.state_dir / "setup_token"
    generated = token_file.read_text()
    assert re.fullmatch(r"[0-9a-f]{64}", generated)
    assert token_file.stat().st_mode & 0o777 == 0o600
    assert svc.auth_token() == generated

    # A restart reuses the same token.
    run_hooks(hooks, hook_ctx)
    assert token_file.read_text() == generated


def test_bifrost_user_supplied_setup_token_wins(tmp_path: Path) -> None:
    """A user-typed setup_token option beats the generated file."""
    ctx = service_ctx(tmp_path, name="bifrost", options={"setup_token": "operator-token"})
    svc = load_service_spec(_DECLARATIVE_DIR / "bifrost.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.config.auth is not None
    assert svc.config.auth.fallback == "operator-token"

    # The pre-start hook still writes the generated token to the state
    # file -- the operator's value still wins over it.
    hooks = list(svc.config.pre_start_hooks)
    run_hooks(
        hooks,
        PreStartHookContext(service=svc, state_dir=ctx.state_dir, data_dir=ctx.data_dir),
    )
    generated = (ctx.state_dir / "setup_token").read_text().strip()
    assert generated
    assert generated != "operator-token"
    assert svc.auth_token() == "operator-token"


def test_bifrost_ui_panels_include_auth_token(tmp_path: Path) -> None:
    """The bifrost spec opts in to the ``auth_token`` panel; the framework honours it."""
    svc = _load_spec("bifrost.yaml", tmp_path)
    assert "auth_token" in svc.ui_panels


def test_sillytavern_ui_panels_additive_to_default(tmp_path: Path) -> None:
    """SillyTavern's YAML declares ``container_info`` and ``log_tail``.

    The default docker set is ``(service_info, container_info,
    log_tail)``; the YAML entries are already in the default so the
    additive merge is a no-op. ``service_info`` is always present so
    the install / start / stop controls render.

    ``configure`` is auto-included at the bottom because sillytavern
    declares an ``options:`` block (ADR-036). The live operational
    info stays at the top; ``configure`` is the least-frequent action.
    """
    svc = _load_spec("sillytavern.yaml", tmp_path)
    assert svc.ui_panels == ("service_info", "container_info", "log_tail", "configure")


# --- ntfy-specific --------------------------------------------------------


def test_ntfy_identity(tmp_path: Path) -> None:
    """ntfy's identity / category / description match the spec's surface."""
    svc = _load_spec("ntfy.yaml", tmp_path)
    assert svc.name == "ntfy"
    assert svc.display_name == "ntfy"
    assert svc.category == ServiceCategory.UTILITY
    assert svc.description == "Push notification server"


def test_ntfy_image_and_container(tmp_path: Path) -> None:
    """Image ref + container name + port mapping + health probe match upstream."""
    svc = _load_spec("ntfy.yaml", tmp_path)
    assert svc.image_ref == "binwiederhier/ntfy:latest"
    assert svc.container_name == "ntfy"
    # Host port resolves from ``$options.listen_port`` (default 8092);
    # ntfy's internal port is 80.
    assert svc.config.listen_port == 8092
    assert svc.config.internal_port == 80
    assert svc.listen_address == "0.0.0.0:8092"
    # ntfy's dedicated health endpoint returns {"healthy": true} JSON.
    assert svc.config.health_probe_path == "/v1/health"


def test_ntfy_persistent_cache_paths(tmp_path: Path) -> None:
    """ntfy's cache volume + cache file env vars resolve correctly.

    ``NTFY_CACHE_FILE`` MUST be the *container* path
    (``/var/cache/ntfy/cache.db``), not the host path. ntfy reads
    this env var inside the container where only the bind-mount
    target (``/var/cache/ntfy``) exists — a host path would be a
    literal string inside the container, ``os.Stat`` would fail, and
    ntfy would FATAL out with "cache database directory ... does not
    exist or is not accessible". Verified empirically: running the
    exact ``docker run`` command the framework constructs with a
    host-path NTFY_CACHE_FILE reproduces the FATAL, exit_code=1.

    ``NTFY_ATTACHMENT_CACHE_DIR`` is intentionally NOT set by
    default: ntfy refuses to start if ``attachment-cache-dir`` is
    set without ``base-url`` (see
    https://docs.ntfy.sh/config/#message-attachments), and
    ``base_url`` defaults to "" for self-hosted setups that don't
    yet have a public hostname. The typed ``attachment_cache_dir``
    option stays empty by default; ntfy treats an empty string env
    var the same as "not set".
    """
    ctx = service_ctx(tmp_path, name="ntfy")
    svc = load_service_spec(_DECLARATIVE_DIR / "ntfy.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    volumes = svc.config.extra_volumes
    # The bind mount maps ``$data_dir/cache`` on the host to
    # ``/var/cache/ntfy`` in the container. ``NTFY_CACHE_FILE`` is
    # the CONTAINER path; the bind mount makes the two equivalent
    # from ntfy's perspective.
    assert volumes["/var/cache/ntfy"] == str(ctx.data_dir / "cache")
    assert svc.config.extra_env["NTFY_CACHE_FILE"] == "/var/cache/ntfy/cache.db"
    # Attachment cache is opt-in: empty string means ntfy disables it.
    assert svc.config.extra_env["NTFY_ATTACHMENT_CACHE_DIR"] == ""
    assert svc.config.extra_env["NTFY_AUTH_DEFAULT_ACCESS"] == "read-write"
    # The typed option reflects the same default.
    assert svc.options.attachment_cache_dir == ""  # type: ignore[attr-defined]
    assert svc.options.base_url == ""  # type: ignore[attr-defined]


def test_ntfy_pins_serve_subcommand(tmp_path: Path) -> None:
    """ntfy's image has ``ENTRYPOINT=[ntfy]`` and an empty ``CMD``.

    Without an explicit subcommand ``docker run`` would invoke
    ``ntfy`` (no args), print help, and exit without starting the
    server. Pinning ``extra_args: ["serve"]`` makes the container
    run ``ntfy serve`` so the web UI and HTTP API actually come up.
    All other ntfy config (cache file, base URL, etc.) flows through
    ``NTFY_*`` env vars and doesn't need to be duplicated here.
    """
    ctx = service_ctx(tmp_path, name="ntfy")
    svc = load_service_spec(_DECLARATIVE_DIR / "ntfy.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.config.extra_args == ["serve"]


def test_ntfy_options_have_configure_panel(tmp_path: Path) -> None:
    """ntfy declares an ``options:`` block so ``configure`` auto-includes (ADR-036)."""
    svc = _load_spec("ntfy.yaml", tmp_path)
    assert svc.options.listen_port == 8092  # type: ignore[attr-defined]
    assert svc.options.tz == "UTC"  # type: ignore[attr-defined]
    assert svc.options.base_url == ""  # type: ignore[attr-defined]
    assert svc.options.attachment_cache_dir == ""  # type: ignore[attr-defined]
    assert svc.options.auth_default_access == "read-write"  # type: ignore[attr-defined]
    assert svc.options.extra_env == {}  # type: ignore[attr-defined]
    assert "configure" in svc.ui_panels


# --- dashboard-specific ----------------------------------------------------


def test_dashboard_identity(tmp_path: Path) -> None:
    """The dashboard's identity / category / canonical name match the spec."""
    svc = _load_spec("dashboard.yaml", tmp_path)
    assert svc.name == "dashboard"
    assert svc.display_name == "Cluster Dashboard"
    assert svc.category == ServiceCategory.UTILITY
    # The cluster-wide, node-independent label (ADR-051).
    assert svc.canonical_name() == "dashboard"


def test_dashboard_image_and_ports(tmp_path: Path) -> None:
    """The pinned image and the published port match the verified tag."""
    svc = _load_spec("dashboard.yaml", tmp_path)
    assert svc.image_ref == "ghcr.io/gethomepage/homepage:v2.8.0"
    # Host 8093 -> the image's own container port 3000.
    assert svc.config.listen_port == 8093
    assert svc.config.internal_port == 3000
    assert svc.listen_address == "0.0.0.0:8093"
    # The image's own healthcheck endpoint.
    assert svc.config.health_probe_path == "/api/healthcheck"
    # The host allow-list is mandatory — the image rejects other hosts.
    assert svc.config.extra_env["HOMEPAGE_ALLOWED_HOSTS"] == "*"


def test_dashboard_mounts_the_config_dir_and_materialises_the_body(tmp_path: Path) -> None:
    """The config dir is the image's config dir; the hook writes services.yaml."""
    ctx = service_ctx(tmp_path, name="dashboard")
    svc = load_service_spec(_DECLARATIVE_DIR / "dashboard.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    # The image reads $CONF_DIR = /app/config.
    assert svc.config.extra_volumes["/app/config"] == str(ctx.config_dir)
    hooks = [
        h for h in svc.config.pre_start_hooks if h["kind"] == "materialize_orchestrator_config"
    ]
    assert len(hooks) == 1
    # The key selects the body's slice the image reads; a body without it
    # fails the start loudly instead of serving a stale file (ADR-038).
    assert hooks[0]["key"] == "services"
    assert hooks[0]["format"] == "yaml"
    assert hooks[0]["target"] == str(ctx.config_dir / "services.yaml")


# --- prometheus-specific ---------------------------------------------------


def test_prometheus_identity(tmp_path: Path) -> None:
    """Prometheus's identity / category / description match the spec's surface."""
    svc = _load_spec("prometheus.yaml", tmp_path)
    assert svc.name == "prometheus"
    assert svc.display_name == "Prometheus"
    assert svc.category == ServiceCategory.UTILITY
    assert svc.description == "Metrics collection and time-series database"


def test_prometheus_image_and_container(tmp_path: Path) -> None:
    """Image ref + container name + port mapping + health probe match upstream."""
    svc = _load_spec("prometheus.yaml", tmp_path)
    assert svc.image_ref == "prom/prometheus:latest"
    assert svc.container_name == "prometheus"
    # Host 9095 (9090 is the worker API's) -> container 9090.
    assert svc.config.listen_port == 9095
    assert svc.config.internal_port == 9090
    assert svc.listen_address == "0.0.0.0:9095"
    # Prometheus exposes /-/healthy ("Prometheus Server is Healthy.").
    assert svc.config.health_probe_path == "/-/healthy"


def test_prometheus_mounts_config_and_data_dirs(tmp_path: Path) -> None:
    """The config dir and the TSDB dir are bind-mounted at the image's paths.

    Upstream's Dockerfile declares ``VOLUME ["/prometheus"]`` and its
    default CMD points ``--config.file`` at
    ``/etc/prometheus/prometheus.yml``; the docs tell operators to bind
    mount the config dir onto ``/etc/prometheus`` and the data dir onto
    ``/prometheus``.
    """
    ctx = service_ctx(tmp_path, name="prometheus")
    svc = load_service_spec(_DECLARATIVE_DIR / "prometheus.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    volumes = svc.config.extra_volumes
    assert volumes["/etc/prometheus"] == str(ctx.config_dir)
    assert volumes["/prometheus"] == str(ctx.data_dir / "data")


def test_prometheus_command_args_replace_image_cmd(tmp_path: Path) -> None:
    """``extra_args`` re-declares the image CMD's flags plus retention.

    The framework passes ``extra_args`` as the container COMMAND, which
    REPLACES the image CMD (upstream's CMD is
    ``--config.file=... --storage.tsdb.path=...``), so both flags have
    to be present here.
    """
    ctx = service_ctx(tmp_path, name="prometheus")
    svc = load_service_spec(_DECLARATIVE_DIR / "prometheus.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    args = svc.config.extra_args
    assert "--config.file=/etc/prometheus/prometheus.yml" in args
    assert "--storage.tsdb.path=/prometheus" in args
    assert "--storage.tsdb.retention.time=15d" in args
    # The retention flag tracks the option (default 15d).
    assert svc.options.retention_time == "15d"  # type: ignore[attr-defined]


def test_prometheus_retention_option_feeds_command_arg(tmp_path: Path) -> None:
    """Overriding the retention option changes the container flag."""
    ctx = service_ctx(tmp_path, name="prometheus", options={"retention_time": "30d"})
    svc = load_service_spec(_DECLARATIVE_DIR / "prometheus.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert "--storage.tsdb.retention.time=30d" in svc.config.extra_args


def test_prometheus_data_dir_hook_makes_tsdb_writable(tmp_path: Path) -> None:
    """The TSDB dir is prepared for uid 65534 (the image runs as ``nobody``).

    The upstream Dockerfile does ``USER nobody``, so the bind-mounted
    host dir has to be writable by 65534 or Prometheus fails to open
    the storage. The spec declares the ``ensure_writable_dir``
    pre-start hook for it.
    """
    svc = _load_spec("prometheus.yaml", tmp_path)
    hooks = [h for h in svc.config.pre_start_hooks if h["kind"] == "ensure_writable_dir"]
    assert len(hooks) == 1
    assert hooks[0]["uid"] == 65534
    assert hooks[0]["gid"] == 65534
    assert hooks[0]["target"] == str(tmp_path / "data" / "data")


def test_prometheus_keyed_config_hooks_split_one_config_body(tmp_path: Path) -> None:
    """Three keyed hooks consume ONE orchestrator body, writing three files.

    Each entry picks its slice out of the same config dict via ``key``;
    the targets are host paths in the mounted config dir (which the
    container sees at ``/etc/prometheus``).
    """
    ctx = service_ctx(tmp_path, name="prometheus")
    svc = load_service_spec(_DECLARATIVE_DIR / "prometheus.yaml", ctx=ctx)
    materialize = [
        h for h in svc.config.pre_start_hooks if h["kind"] == "materialize_orchestrator_config"
    ]
    assert len(materialize) == 3
    by_key = {h["key"]: h for h in materialize}
    assert set(by_key) == {"prometheus", "targets", "rules"}
    assert by_key["prometheus"]["target"] == str(ctx.config_dir / "prometheus.yml")
    assert by_key["prometheus"]["format"] == "yaml"
    assert by_key["targets"]["target"] == str(ctx.config_dir / "file_sd" / "targets.json")
    assert by_key["targets"]["format"] == "json"
    assert by_key["rules"]["target"] == str(ctx.config_dir / "rules" / "fleet.yml")
    assert by_key["rules"]["format"] == "yaml"


def test_prometheus_keyed_hooks_write_one_body_across_three_files(
    tmp_path: Path,
) -> None:
    """Running the spec's hooks splits the pending body into the three files."""
    ctx = service_ctx(tmp_path, name="prometheus")
    svc = load_service_spec(_DECLARATIVE_DIR / "prometheus.yaml", ctx=ctx)
    body = {
        "prometheus": {"global": {"scrape_interval": "15s"}},
        "targets": [{"targets": ["127.0.0.1:9090"], "labels": {"job": "worker"}}],
        "rules": [{"name": "always", "rules": []}],
    }
    svc._pending_orchestrator_config = body  # type: ignore[attr-defined]
    run_hooks(
        list(svc.config.pre_start_hooks),
        PreStartHookContext(service=svc, state_dir=ctx.state_dir, data_dir=ctx.data_dir),
    )
    assert yaml.safe_load((ctx.config_dir / "prometheus.yml").read_text()) == body["prometheus"]
    assert json.loads((ctx.config_dir / "file_sd" / "targets.json").read_text()) == body["targets"]
    assert yaml.safe_load((ctx.config_dir / "rules" / "fleet.yml").read_text()) == body["rules"]


def test_prometheus_disables_puid_pgid_defaults(tmp_path: Path) -> None:
    """The image ignores PUID/PGID and runs as nobody — no host-uid chown."""
    svc = _load_spec("prometheus.yaml", tmp_path)
    assert svc.config.puid_default is False
    assert svc.config.pgid_default is False


def test_prometheus_options_have_configure_panel(tmp_path: Path) -> None:
    """Prometheus declares an ``options:`` block so ``configure`` auto-includes."""
    svc = _load_spec("prometheus.yaml", tmp_path)
    assert svc.options.listen_port == 9095  # type: ignore[attr-defined]
    assert svc.options.extra_env == {}  # type: ignore[attr-defined]
    assert svc.options.extra_mounts == {}  # type: ignore[attr-defined]
    assert "configure" in svc.ui_panels


# --- freshrss-specific ----------------------------------------------------


def test_freshrss_identity(tmp_path: Path) -> None:
    """FreshRSS's identity / category / description match the spec's surface."""
    svc = _load_spec("freshrss.yaml", tmp_path)
    assert svc.name == "freshrss"
    assert svc.display_name == "FreshRSS"
    assert svc.category == ServiceCategory.UTILITY
    assert svc.description == "Self-hosted RSS feed aggregator"


def test_freshrss_image_and_container(tmp_path: Path) -> None:
    """Image ref + container name + port mapping match upstream defaults."""
    svc = _load_spec("freshrss.yaml", tmp_path)
    assert svc.image_ref == "freshrss/freshrss:edge"
    assert svc.container_name == "freshrss"
    # Host port resolves from ``$options.listen_port`` (default 8081);
    # Apache inside the container listens on 80.
    assert svc.config.listen_port == 8081
    assert svc.config.internal_port == 80
    assert svc.listen_address == "0.0.0.0:8081"


def test_freshrss_persistent_volumes(tmp_path: Path) -> None:
    """FreshRSS's data + extensions volumes resolve against ``ctx.data_dir``.

    The Apache ``www-data`` UID inside the container writes feeds and
    SQLite into ``/var/www/FreshRSS/data``; the bind-mount maps that
    to ``$data_dir/data`` on the host so user accounts, feed state,
    and configuration survive container restarts. ``extensions``
    follows the same pattern for third-party extensions.
    """
    ctx = service_ctx(tmp_path, name="freshrss")
    svc = load_service_spec(_DECLARATIVE_DIR / "freshrss.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    volumes = svc.config.extra_volumes
    assert volumes["/var/www/FreshRSS/data"] == str(ctx.data_dir / "data")
    assert volumes["/var/www/FreshRSS/extensions"] == str(ctx.data_dir / "extensions")
    # CRON_MIN drives the built-in feed-refresh cron; default is the
    # recommended "13,43" cadence from the upstream docs.
    assert svc.config.extra_env["CRON_MIN"] == "13,43"


def test_freshrss_options_have_configure_panel(tmp_path: Path) -> None:
    """FreshRSS declares an ``options:`` block so ``configure`` auto-includes."""
    svc = _load_spec("freshrss.yaml", tmp_path)
    assert svc.options.listen_port == 8081  # type: ignore[attr-defined]
    assert svc.options.tz == "UTC"  # type: ignore[attr-defined]
    assert svc.options.cron_min == "13,43"  # type: ignore[attr-defined]
    assert svc.options.extra_env == {}  # type: ignore[attr-defined]
    assert svc.options.extra_mounts == {}  # type: ignore[attr-defined]
    assert "configure" in svc.ui_panels


# --- vaultwarden-specific -------------------------------------------------


def test_vaultwarden_identity(tmp_path: Path) -> None:
    """Vaultwarden's identity / category / description match the spec's surface."""
    svc = _load_spec("vaultwarden.yaml", tmp_path)
    assert svc.name == "vaultwarden"
    assert svc.display_name == "Vaultwarden"
    assert svc.category == ServiceCategory.UTILITY
    assert svc.description == "Self-hosted password manager"


def test_vaultwarden_image_and_container(tmp_path: Path) -> None:
    """Image ref + container name + port mapping + health probe match upstream."""
    svc = _load_spec("vaultwarden.yaml", tmp_path)
    assert svc.image_ref == "vaultwarden/server:latest"
    assert svc.container_name == "vaultwarden"
    # Host port resolves from ``$options.listen_port`` (default 8102);
    # the image listens on 80 inside the container.
    assert svc.config.listen_port == 8102
    assert svc.config.internal_port == 80
    assert svc.listen_address == "0.0.0.0:8102"
    # ``/alive`` is Vaultwarden's database-aware readiness route --
    # the same one the image's own HEALTHCHECK uses.
    assert svc.config.health_probe_path == "/alive"
    assert svc.config.web_ui_path == "/"
    # The image runs as root and writes the mounted /data itself; it
    # does not implement PUID/PGID.
    assert svc.config.puid_default is False
    assert svc.config.pgid_default is False


def test_vaultwarden_persists_the_vault_under_the_data_dir(tmp_path: Path) -> None:
    """``/data`` maps to ``$data_dir/data`` -- database, keys, attachments."""
    ctx = service_ctx(tmp_path, name="vaultwarden")
    svc = load_service_spec(_DECLARATIVE_DIR / "vaultwarden.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.config.extra_volumes["/data"] == str(ctx.data_dir / "data")


def test_vaultwarden_env_mapping(tmp_path: Path) -> None:
    """The env block carries the public URL, the signup flags and the client IP header."""
    svc = _load_spec("vaultwarden.yaml", tmp_path)
    env = svc.config.extra_env
    assert env["DOMAIN"] == "http://localhost"
    assert env["ROCKET_ADDRESS"] == "0.0.0.0"
    assert env["ROCKET_PORT"] == "80"
    # Bool options become the lowercase strings docker expects.
    assert env["SIGNUPS_ALLOWED"] == "true"
    assert env["SIGNUPS_VERIFY"] == "false"
    assert env["INVITATIONS_ALLOWED"] == "false"
    # Traefik forwards the client address in X-Forwarded-For; "local"
    # trusts it from the ingress network only.
    assert env["IP_HEADER"] == "X-Forwarded-For"
    assert env["IP_HEADER_TRUSTED_PROXIES"] == "local"
    assert env["TZ"] == "UTC"
    assert env["LOG_LEVEL"] == "info"
    # ADMIN_TOKEN is owned by the ``auth`` block, never by the env block.
    assert "ADMIN_TOKEN" not in env
    # The SMTP variables that must appear together are deliberately
    # absent: Vaultwarden counts an empty value as "set" -- a lone
    # SMTP_HOST/SMTP_FROM stops the container from booting, and an
    # empty SMTP_USERNAME/SMTP_PASSWORD pair makes the client
    # authenticate against a relay that needs no login. They are
    # configured through the ``extra_env`` map instead.
    assert "SMTP_HOST" not in env
    assert "SMTP_FROM" not in env
    assert "SMTP_USERNAME" not in env
    assert "SMTP_PASSWORD" not in env


def test_vaultwarden_option_defaults(tmp_path: Path) -> None:
    """The typed options carry the documented defaults."""
    svc = _load_spec("vaultwarden.yaml", tmp_path)
    assert svc.options.listen_port == 8102  # type: ignore[attr-defined]
    assert svc.options.domain == "http://localhost"  # type: ignore[attr-defined]
    assert svc.options.tz == "UTC"  # type: ignore[attr-defined]
    assert svc.options.log_level == "info"  # type: ignore[attr-defined]
    assert svc.options.admin_token is None  # type: ignore[attr-defined]
    # Signup is open for the first account, mail-dependent features are off.
    assert svc.options.signups_allowed is True  # type: ignore[attr-defined]
    assert svc.options.signups_verify is False  # type: ignore[attr-defined]
    assert svc.options.invitations_allowed is False  # type: ignore[attr-defined]
    assert svc.options.smtp_port == 587  # type: ignore[attr-defined]
    assert svc.options.smtp_security == "starttls"  # type: ignore[attr-defined]
    assert svc.options.smtp_from_name == "Vaultwarden"  # type: ignore[attr-defined]
    assert svc.options.extra_env == {}  # type: ignore[attr-defined]
    assert svc.options.extra_mounts == {}  # type: ignore[attr-defined]
    # ``configure`` auto-includes for any service with options (ADR-036).
    assert "configure" in svc.ui_panels


def test_vaultwarden_admin_token_is_persistent_and_private(tmp_path: Path) -> None:
    """The admin token is generated once, kept at 0600, and reused on the next start."""
    ctx = service_ctx(tmp_path, name="vaultwarden")
    svc = load_service_spec(_DECLARATIVE_DIR / "vaultwarden.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    hooks = list(svc.config.pre_start_hooks)
    assert len(hooks) == 1
    assert hooks[0]["kind"] == "ensure_persistent_token"
    assert hooks[0]["target"] == str(ctx.state_dir / "admin_token")
    assert hooks[0]["mode"] == "0o600"

    hook_ctx = PreStartHookContext(service=svc, state_dir=ctx.state_dir, data_dir=ctx.data_dir)
    run_hooks(hooks, hook_ctx)
    token_file = ctx.state_dir / "admin_token"
    generated = token_file.read_text()
    assert generated
    assert token_file.stat().st_mode & 0o777 == 0o600
    assert svc.auth_token() == generated

    # A restart reuses the same token.
    run_hooks(hooks, hook_ctx)
    assert token_file.read_text() == generated


def test_vaultwarden_fixed_admin_token_wins_over_the_generated_file(tmp_path: Path) -> None:
    """A user-typed admin_token (e.g. an Argon2id PHC string) beats the state file."""
    phc = "$argon2id$v=19$m=19456,t=2,p=1$c2FsdA$aGFzaA"
    ctx = service_ctx(tmp_path, name="vaultwarden", options={"admin_token": phc})
    svc = load_service_spec(_DECLARATIVE_DIR / "vaultwarden.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.config.auth is not None
    assert svc.config.auth.token_env_var == "ADMIN_TOKEN"
    assert svc.config.auth.token_file == ctx.state_dir / "admin_token"
    assert svc.config.auth.token_file_mode == 0o600
    assert svc.config.auth.fallback == phc

    # The pre-start hook writes the generated token to the state file --
    # and the fixed option still wins over it.
    hooks = list(svc.config.pre_start_hooks)
    run_hooks(
        hooks,
        PreStartHookContext(service=svc, state_dir=ctx.state_dir, data_dir=ctx.data_dir),
    )
    token_file = ctx.state_dir / "admin_token"
    generated = token_file.read_text().strip()
    assert generated
    assert generated != phc
    assert svc.auth_token() == phc


# --- speaches-specific ----------------------------------------------------


def test_speaches_identity(tmp_path: Path) -> None:
    """Speaches' identity / ports / probe match the spec's surface."""
    svc = _load_spec("speaches.yaml", tmp_path)
    assert svc.name == "speaches"
    assert svc.display_name == "Speaches"
    assert svc.category.value == "media"
    assert svc.description == "OpenAI-compatible TTS and STT server"
    assert svc.image_ref == "ghcr.io/speaches-ai/speaches:latest-cuda"
    # Host port 8001; uvicorn listens on 8000 inside the image.
    assert svc.config.listen_port == 8001
    assert svc.config.internal_port == 8000
    assert svc.listen_address == "0.0.0.0:8001"
    # ``/health`` is the public, unauthenticated probe route.
    assert svc.config.health_probe_path == "/health"
    # The Gradio playground sits at the root of the container.
    assert svc.config.web_ui_path == "/"
    # The CUDA image serves the speech models on the GPU.
    assert svc.config.gpu_flags == ["all"]
    # The image runs as a fixed ``ubuntu`` (uid 1000) and ignores PUID/PGID.
    assert svc.config.puid_default is False
    assert svc.config.pgid_default is False


def test_speaches_binds_the_vault_hf_cache(tmp_path: Path) -> None:
    """The service reads the vault's HuggingFace cache — the same dir the source writes.

    speaches has no model store of its own: it reads ``HF_HUB_CACHE``. The
    Genesis HuggingFace source writes its models into the very same
    layout, so "what is in the vault is what speaches sees".
    """
    ctx = service_ctx(tmp_path, name="speaches")
    svc = load_service_spec(_DECLARATIVE_DIR / "speaches.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    hub_cache = ctx.vault_path / "huggingface" / "hub"
    assert svc.config.extra_volumes["/home/ubuntu/.cache/huggingface/hub"] == str(hub_cache)
    assert svc.config.extra_env["HF_HUB_CACHE"] == "/home/ubuntu/.cache/huggingface/hub"

    # A model acquired into the vault's cache is visible to both sides.
    snapshot = hub_cache / "models--speaches-ai--Kokoro-82M-v1.0-ONNX" / "snapshots" / "abc123"
    snapshot.mkdir(parents=True)
    (snapshot / "README.md").write_text("---\nlibrary_name: onnx\n---\n")
    (snapshot / "model.onnx").write_bytes(b"onnx-weights")
    (snapshot / "voices.bin").write_bytes(b"voices")

    source = HuggingFaceSource(source_ctx(tmp_path, name="huggingface", local_path=hub_cache))
    discovered = source.walk()
    assert [entry.native_id for entry in discovered] == ["speaches-ai/Kokoro-82M-v1.0-ONNX"]
    # The volume the container gets points at that very directory.
    assert svc.config.extra_volumes["/home/ubuntu/.cache/huggingface/hub"] == str(hub_cache)


def test_speaches_declares_no_pre_start_hooks(tmp_path: Path) -> None:
    """The service does not touch the vault's permissions.

    The mount target is shared vault state: the worker neither chowns nor
    chmods it. The image runs as uid 1000, and the operator fixes a
    mismatched uid once (see the spec's header).
    """
    svc = _load_spec("speaches.yaml", tmp_path)
    assert svc.config.pre_start_hooks == ()


def test_speaches_hf_cache_dir_option_overrides_the_vault(tmp_path: Path) -> None:
    """The cache directory is user-overridable — e.g. to a relocated HF cache."""
    elsewhere = tmp_path / "elsewhere"
    ctx = service_ctx(tmp_path, name="speaches", options={"hf_cache_dir": str(elsewhere)})
    svc = load_service_spec(_DECLARATIVE_DIR / "speaches.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.config.extra_volumes["/home/ubuntu/.cache/huggingface/hub"] == str(elsewhere)


def test_speaches_sets_the_loopback_url_for_the_gradio_api_client(tmp_path: Path) -> None:
    """The Gradio app's own API client is pointed at the container's loopback.

    Upstream's ``base_url_from_gradio_req`` falls back to the URL the BROWSER
    used, which behind the ingress is the public hostname — the call has to
    hairpin back through the proxy and the model dropdowns time out.
    """
    svc = _load_spec("speaches.yaml", tmp_path)
    assert svc.config.extra_env["LOOPBACK_HOST_URL"] == "http://127.0.0.1:8000"
    # The CONTAINER port, not the host port 8001.
    assert svc.config.internal_port == 8000
    assert (
        svc.config.extra_env["LOOPBACK_HOST_URL"] == f"http://127.0.0.1:{svc.config.internal_port}"
    )


def test_speaches_operator_can_override_the_loopback_url(tmp_path: Path) -> None:
    """The ``extra_env`` option wins over the spec's default on a collision."""
    ctx = service_ctx(
        tmp_path,
        name="speaches",
        options={"extra_env": {"LOOPBACK_HOST_URL": "http://speaches:8000"}},
    )
    svc = load_service_spec(_DECLARATIVE_DIR / "speaches.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.config.extra_env["LOOPBACK_HOST_URL"] == "http://speaches:8000"


def test_speaches_extra_env_additions_do_not_drop_the_loopback_default(tmp_path: Path) -> None:
    """An unrelated ``extra_env`` entry must not cost the service its loopback default.

    A map option replaces its own default wholesale, so the default lives in
    the YAML ``env:`` block (which merges additively) and not in the option.
    """
    ctx = service_ctx(tmp_path, name="speaches", options={"extra_env": {"API_KEY": "s3cret"}})
    svc = load_service_spec(_DECLARATIVE_DIR / "speaches.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.config.extra_env["LOOPBACK_HOST_URL"] == "http://127.0.0.1:8000"
    assert svc.config.extra_env["API_KEY"] == "s3cret"


def test_speaches_options_have_configure_panel(tmp_path: Path) -> None:
    """Speaches declares an ``options:`` block so ``configure`` auto-includes (ADR-036)."""
    ctx = service_ctx(tmp_path, name="speaches")
    svc = load_service_spec(_DECLARATIVE_DIR / "speaches.yaml", ctx=ctx)
    assert isinstance(svc, DockerService)
    assert svc.options.listen_port == 8001  # type: ignore[attr-defined]
    assert svc.options.enable_ui is True  # type: ignore[attr-defined]
    assert svc.options.log_level == "info"  # type: ignore[attr-defined]
    assert svc.options.extra_env == {}  # type: ignore[attr-defined]
    assert svc.options.extra_mounts == {}  # type: ignore[attr-defined]
    # The default cache directory is the vault's HuggingFace cache. The
    # option carries the ``$vault_path`` marker; the loader resolves it
    # into the volume it feeds.
    assert svc.config.extra_volumes["/home/ubuntu/.cache/huggingface/hub"] == str(
        ctx.vault_path / "huggingface" / "hub"
    )
    assert "configure" in svc.ui_panels


# --- registry discovers YAMLs ---------------------------------------------


def test_service_registry_discovers_declarative_specs(tmp_path: Path) -> None:
    """``ServiceRegistry`` walks Python + YAML; both built-ins are reachable.

    Uses a minimal ``Settings`` with isolated XDG paths so the
    registry bootstrap doesn't touch the host's real install.
    """
    from genesis_worker.settings import PathsSettings, Settings

    settings = Settings(paths=PathsSettings(state_dir=tmp_path / "state"))
    registry = ServiceRegistry(settings)

    crawl4ai = registry.get("crawl4ai")
    sillytavern = registry.get("sillytavern")
    assert crawl4ai.name == "crawl4ai"
    assert sillytavern.name == "sillytavern"
    # Both should be the framework's DockerService, not the old Python plugins.
    assert isinstance(crawl4ai, DockerService)
    assert isinstance(sillytavern, DockerService)
    # ntfy + freshrss also reachable through the YAML discovery path.
    ntfy = registry.get("ntfy")
    freshrss = registry.get("freshrss")
    assert ntfy.name == "ntfy"
    assert freshrss.name == "freshrss"
    assert isinstance(ntfy, DockerService)
    assert isinstance(freshrss, DockerService)
    # The cluster dashboard rides the same discovery path.
    dashboard = registry.get("dashboard")
    assert dashboard.name == "dashboard"
    assert isinstance(dashboard, DockerService)


def test_no_python_crawl4ai_or_sillytavern_modules() -> None:
    """Phase 3 deletes the old Python service packages — only YAML remains."""
    services_root = Path(__file__).resolve().parent.parent / "services"
    for stale in ("crawl4ai", "sillytavern"):
        assert not (services_root / stale).is_dir(), (
            f"{stale}/ should be deleted in phase 3; "
            f"found {sorted(p.name for p in (services_root / stale).iterdir())}"
        )


# --- romm-specific ---------------------------------------------------------


def test_romm_identity(tmp_path: Path) -> None:
    """ROMM's identity / category / description match the spec's surface."""
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    assert svc.name == "romm"
    assert svc.display_name == "ROMM"
    assert svc.category.value == "media"
    assert svc.description == "Self-hosted ROM library manager"


def test_romm_is_compose_service(tmp_path: Path) -> None:
    """ROMM is a compose-kind service, not docker-kind."""
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    assert not isinstance(svc, DockerService)


def test_romm_compose_config_fields(tmp_path: Path) -> None:
    """Compose-specific fields are wired correctly."""
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    assert svc.config.compose_version == "3.8"
    assert svc.config.listen_host == "0.0.0.0"
    assert svc.config.listen_port == 8101  # 8080 is llama-swap's
    assert svc.config.health_probe_path == "/"
    assert svc.config.compose_template.startswith("version:")
    # template names images via $images.<name> markers (resolved at render)
    assert "$images.romm" in svc.config.compose_template
    assert "$images.romm-db" in svc.config.compose_template
    # image identity is in the framework-level images block
    repos = {img.repo for img in svc.config.images}
    assert repos == {"rommapp/romm", "postgres"}


# --- genesis-agent-context-specific ------------------------------------------


def test_gac_is_compose_service(tmp_path: Path) -> None:
    """GAC is a compose-kind service (two published ports: UI + API)."""
    svc = load_service_spec(
        _DECLARATIVE_DIR / "genesis-agent-context.yaml",
        ctx=service_ctx(tmp_path, name="genesis-agent-context"),
    )
    assert isinstance(svc, ComposeService)
    assert not isinstance(svc, DockerService)
    assert svc.name == "genesis-agent-context"
    assert svc.display_name == "Genesis Agent Context"
    assert svc.category.value == "utility"
    caps = svc.capabilities()
    assert caps.has_web_ui is True
    assert caps.can_install is True


def test_gac_compose_config_fields(tmp_path: Path) -> None:
    """GAC compose config: ports 3001/8766, health on the API /health, GHCR image."""
    svc = load_service_spec(
        _DECLARATIVE_DIR / "genesis-agent-context.yaml",
        ctx=service_ctx(tmp_path, name="genesis-agent-context"),
    )
    assert isinstance(svc, ComposeService)
    assert svc.config.compose_version == "3.8"
    assert svc.config.listen_port == 3001
    assert svc.config.health_probe_path == "/"
    template = svc.config.compose_template
    assert ":3001" in template and ":8766" in template
    assert "127.0.0.1:8766/health" in template
    assert ":/home/gac/.config" in template  # image home is /home/gac, not /home/genesis
    repos = {img.repo for img in svc.config.images}
    assert repos == {"ghcr.io/genesis-scaffolding/genesis-agent-context"}


def test_romm_runtime_port_follows_option(tmp_path: Path) -> None:
    """config.listen_port tracks options.listen_port — single source of truth.

    The health probe and web UI endpoint use config.listen_port; the
    compose file binds options.listen_port. They must be the same value,
    including when the user overrides the option.
    """
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    assert svc.config.listen_port == 8101
    assert svc.config.listen_host == "0.0.0.0"

    svc2 = load_service_spec(
        _DECLARATIVE_DIR / "romm.yaml",
        ctx=service_ctx(tmp_path, name="romm", options={"listen_port": 9090}),
    )
    assert svc2.config.listen_port == 9090
    # the compose file binds the same overridden port
    assert "0.0.0.0:9090:8080" in svc2.config.compose_template


def test_romm_options_have_configure_panel(tmp_path: Path) -> None:
    """ROMM's options are app-tuning only — image identity is NOT an option."""
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    assert svc.options.listen_port == 8101  # type: ignore[attr-defined]
    assert svc.options.db_name == "romm"  # type: ignore[attr-defined]
    assert svc.options.db_user == "romm"  # type: ignore[attr-defined]
    assert svc.options.db_password == "changeme"  # type: ignore[attr-defined]
    # image version is framework-level, not a user option
    assert not hasattr(svc.options, "romm_version")
    assert not hasattr(svc.options, "postgres_version")
    assert "configure" in svc.ui_panels


def test_romm_compose_template_resolves_placeholders(tmp_path: Path) -> None:
    """The compose template has had $placeholder strings resolved by the loader.

    After loading, the template contains concrete paths (no $state_dir,
    no $data_dir, no $options.X markers) because the loader substituted
    them against the service context at construction time.
    """
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    template = svc.config.compose_template
    # No raw placeholder markers remain — except the image markers
    # ($images.<name>), which are deliberately kept for render-time substitution.
    assert "$state_dir" not in template
    assert "$data_dir" not in template
    assert "$images.romm" in template  # image marker, resolved at render
    assert "$images.romm-db" in template  # image marker, resolved at render
    assert "$options.db_name" not in template  # other options resolved at load
    # Concrete paths are present.
    assert "config" in template  # $state_dir/config
    volumes = yaml.safe_load(template)["services"]["romm"]["volumes"]
    # $options.roms_dir -> <media vault>/romm/roms, mounted at the
    # library's roms collection — not at the library root.
    assert f"{tmp_path}/media-vault/romm/roms:/romm/library/roms" in volumes
    assert f"{tmp_path}/media-vault/romm/roms:/romm/library" not in volumes
    # $options.bios_dir -> <media vault>/romm/bios, mounted at the
    # library's bios collection (the firmware upload target).
    assert f"{tmp_path}/media-vault/romm/bios:/romm/library/bios" in volumes


def test_romm_render_includes_options_and_dirs(tmp_path: Path) -> None:
    """The written compose file has concrete options + state/data dirs.

    Guards the $placeholder unification: the template references
    ``$options.db_name`` / ``$options.db_password`` / ``$options.romm_version``
    and ``$state_dir`` / ``$data_dir``. The loader substitutes these at
    load time, so the stored template is final and the written file has
    concrete values — no empty strings, no ``{{ }}`` markers.
    """
    import re

    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    path = svc._render_compose_file()
    rendered = path.read_text()
    # option-derived values land in the file
    assert "POSTGRES_DB: romm" in rendered
    assert "POSTGRES_USER: romm" in rendered
    assert 'POSTGRES_PASSWORD: "changeme"' in rendered
    # image tags are substituted at render time with the load-time defaults
    assert "image: rommapp/romm:latest" in rendered
    assert "image: postgres:16-alpine" in rendered
    # no unresolved markers of either templating layer
    assert "{{" not in rendered
    assert "$options." not in rendered
    # state/data dir-derived volume paths are concrete, not empty
    assert not re.search(r"^\s*- :/", rendered, re.MULTILINE)
    assert f"{tmp_path}/media-vault/romm/roms:/romm/library/roms" in rendered
    assert f"{tmp_path}/media-vault/romm/bios:/romm/library/bios" in rendered
    assert f"{tmp_path}/media-vault/romm/assets:/romm/assets" in rendered
    assert f"{tmp_path}/media-vault/romm/resources:/romm/resources" in rendered
    assert f"{tmp_path}/state/db:/var/lib/postgresql/data" in rendered


def test_romm_images_are_real_installables(tmp_path: Path) -> None:
    """Every declared image is a real DockerImageInstall — registry tags,

    not a template hash. romm and postgres are both declared, both
    versionable, each with its own installable.
    """
    from genesis_worker.utils.services.docker_service import DockerImageInstall

    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    installables = svc.installs()
    assert len(installables) == 2
    assert all(isinstance(i, DockerImageInstall) for i in installables)
    typed_installables = cast(list[DockerImageInstall], installables)
    refs = {i.image_ref for i in typed_installables}
    assert refs == {"rommapp/romm:latest", "postgres:16-alpine"}
    # installed_version is a real tag (or None before first install),
    # never a template hash.
    for i in typed_installables:
        assert i.installed_version() in (None, i.image_ref.split(":", 1)[1])


def test_romm_render_uses_recorded_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorded version selection reaches the rendered compose file.

    Simulates the user having installed rommapp/romm:2.9.1 from the GUI:
    the selection file exists, and render substitutes the tracked tag
    marker with the selected tag.
    """
    from genesis_worker.utils.services.docker_service import DockerImageInstall

    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    installable = cast(DockerImageInstall, svc.installs()[0])
    installable._record_selection("2.9.1")
    # rebuild so the installable reads the fresh selection
    svc2 = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc2, ComposeService)
    rendered = svc2._render_compose_file().read_text()
    assert "image: rommapp/romm:2.9.1" in rendered
    # the other image keeps its load-time default tag
    assert "image: postgres:16-alpine" in rendered


def test_romm_is_available_reflects_images(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """is_available() reflects whether all images in the compose file are present."""
    monkeypatch.setattr(
        "genesis_worker.utils.process.docker.DockerContainer.image_present",
        staticmethod(lambda image: True),
    )
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert svc.is_available() is True

    monkeypatch.setattr(
        "genesis_worker.utils.process.docker.DockerContainer.image_present",
        staticmethod(lambda image: False),
    )
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert svc.is_available() is False


def test_romm_ui_panels_include_compose_status(tmp_path: Path) -> None:
    """ROMM's compose service includes container_info and log_tail panels."""
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    assert "service_info" in svc.ui_panels
    assert "container_info" in svc.ui_panels
    assert "log_tail" in svc.ui_panels
    assert "configure" in svc.ui_panels


def test_romm_runs_as_the_declared_user(tmp_path: Path) -> None:
    """The app container runs as the host user, not as root.

    The upstream image has no USER directive: as root it would write
    root-owned files into the bind-mounted library and lock the operator
    out of their own ROMs.
    """
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    rendered = svc._render_compose_file().read_text()
    assert 'user: "1000:1000"' in rendered

    svc2 = load_service_spec(
        _DECLARATIVE_DIR / "romm.yaml",
        ctx=service_ctx(tmp_path, name="romm", options={"puid": 1500, "pgid": 1600}),
    )
    assert isinstance(svc2, ComposeService)
    assert 'user: "1500:1600"' in svc2._render_compose_file().read_text()


def test_romm_declares_writable_dir_hooks_for_library_and_config(tmp_path: Path) -> None:
    """The bind-mount targets are created by the worker, as the host user.

    A compose spec declares its mounts in the template, so the framework's
    volume pre-creation never runs — Docker would create the missing
    directories as root.
    """
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    hooks = [h for h in svc.config.pre_start_hooks if h.get("kind") == "ensure_writable_dir"]
    targets = {h["target"]: h for h in hooks}
    assert set(targets) == {
        str(tmp_path / "media-vault" / "romm" / "roms"),
        str(tmp_path / "media-vault" / "romm" / "bios"),
        str(tmp_path / "media-vault" / "romm" / "assets"),
        str(tmp_path / "media-vault" / "romm" / "resources"),
        str(tmp_path / "state" / "config"),
    }
    for hook in targets.values():
        # The uid/gid stay ints after the placeholder pass — the hook
        # chowns to them.
        assert hook["uid"] == 1000
        assert hook["gid"] == 1000


def test_romm_storage_options_default_under_the_romm_vault_dir(tmp_path: Path) -> None:
    """The storage options point into the vault's romm directory."""
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    vault = tmp_path / "media-vault" / "romm"
    for name, leaf in (
        ("roms_dir", "roms"),
        ("bios_dir", "bios"),
        ("assets_dir", "assets"),
        ("resources_dir", "resources"),
    ):
        option = svc.config.option_specs[name]
        assert option.type == "path"
        assert option.default == str(vault / leaf)
        assert option.ui_group == "Storage"


def test_romm_mounts_the_vault_roms_assets_and_resources(tmp_path: Path) -> None:
    """The vault's roms, bios, assets and resources are mounted; the library root is not."""
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    volumes = yaml.safe_load(svc.config.compose_template)["services"]["romm"]["volumes"]
    vault = tmp_path / "media-vault" / "romm"
    assert f"{vault / 'roms'}:/romm/library/roms" in volumes
    assert f"{vault / 'bios'}:/romm/library/bios" in volumes
    assert f"{vault / 'assets'}:/romm/assets" in volumes
    assert f"{vault / 'resources'}:/romm/resources" in volumes
    # Only the roms and bios collections come from the vault — the
    # library root itself is not mapped.
    assert f"{vault / 'roms'}:/romm/library" not in volumes


def test_romm_creates_its_bind_mount_targets_before_compose_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every bind-mount target exists — and is owned by the worker user or the
    declared container uid — when compose comes up.

    A compose spec declares its mounts in the template, so the framework's
    volume pre-creation never runs: Docker would create a missing
    bind-mount source as root, and the non-root app container could not
    write it.
    """
    monkeypatch.setattr(
        DockerComposeStack,
        "pull",
        lambda self: StartResult(ok=True, message="pulled"),
    )

    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)

    targets = [
        tmp_path / "media-vault" / "romm" / "roms",
        tmp_path / "media-vault" / "romm" / "bios",
        tmp_path / "media-vault" / "romm" / "assets",
        tmp_path / "media-vault" / "romm" / "resources",
        tmp_path / "state" / "config",
    ]
    seen: dict[str, tuple[bool, int]] = {}

    def _up(self: DockerComposeStack, *, env: dict[str, str] | None = None) -> StartResult:
        for target in targets:
            seen[str(target)] = (target.is_dir(), target.stat().st_uid if target.exists() else -1)
        return StartResult(ok=True, message="up")

    monkeypatch.setattr(DockerComposeStack, "up", _up)

    result = svc.start()
    assert result.ok, result.message
    assert set(seen) == {str(target) for target in targets}
    for target in targets:
        is_dir, uid = seen[str(target)]
        assert is_dir, f"{target} was not created before compose up"
        # Owned by the worker user that created it, or by the declared
        # container uid — never by the root fallback Docker would use.
        assert uid in (os.getuid(), 1000), f"{target} is owned by uid {uid}"


def test_romm_provider_env_option_is_an_env_map(tmp_path: Path) -> None:
    """The metadata-provider credentials are a free-form env map.

    Every upstream provider variable is configurable without a spec edit —
    the long tail the configure panel's key/value editor handles.
    """
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    assert svc.config.option_specs["extra_env"].type == "env_map"
    assert svc.options.extra_env == {}  # type: ignore[attr-defined]

    svc2 = load_service_spec(
        _DECLARATIVE_DIR / "romm.yaml",
        ctx=service_ctx(
            tmp_path,
            name="romm",
            options={
                "extra_env": {
                    "SCREENSCRAPER_USER": "gen",
                    "SCREENSCRAPER_PASSWORD": "hunter2",
                }
            },
        ),
    )
    assert isinstance(svc2, ComposeService)
    assert svc2.options.extra_env == {  # type: ignore[attr-defined]
        "SCREENSCRAPER_USER": "gen",
        "SCREENSCRAPER_PASSWORD": "hunter2",
    }
    # The map is the container's environment.
    assert svc2.config.extra_env["SCREENSCRAPER_PASSWORD"] == "hunter2"


def test_romm_template_references_the_env_file(tmp_path: Path) -> None:
    """The template reads the framework-managed env file."""
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    assert svc.config.env_file == tmp_path / "state" / "romm.env"
    template = yaml.safe_load(svc.config.compose_template)
    assert template["services"]["romm"]["env_file"] == [str(svc.config.env_file)]


def test_romm_persists_the_auth_secret_key(tmp_path: Path) -> None:
    """The JWT signing key is created once and mounted into the container.

    Without it the image generates a random key on every start, which
    invalidates every session on every restart.
    """
    svc = load_service_spec(_DECLARATIVE_DIR / "romm.yaml", ctx=service_ctx(tmp_path, name="romm"))
    assert isinstance(svc, ComposeService)
    token_hooks = [
        h for h in svc.config.pre_start_hooks if h.get("kind") == "ensure_persistent_token"
    ]
    assert len(token_hooks) == 1
    secret = tmp_path / "state" / "romm_auth_secret"
    assert token_hooks[0]["target"] == str(secret)

    template = yaml.safe_load(svc.config.compose_template)
    romm = template["services"]["romm"]
    assert romm["environment"]["ROMM_AUTH_SECRET_KEY_FILE"] == "/romm/secrets/auth_secret"
    assert f"{secret}:/romm/secrets/auth_secret:ro" in romm["volumes"]


# --- paperless-specific ------------------------------------------------------


def _load_paperless(tmp_path: Path) -> ComposeService:
    svc = load_service_spec(
        _DECLARATIVE_DIR / "paperless.yaml", ctx=service_ctx(tmp_path, name="paperless")
    )
    assert isinstance(svc, ComposeService)
    return svc


def test_paperless_identity(tmp_path: Path) -> None:
    """Paperless-ngx's identity / category / description match the spec's surface."""
    svc = _load_paperless(tmp_path)
    assert svc.name == "paperless"
    assert svc.display_name == "Paperless-ngx"
    assert svc.category.value == "utility"
    assert svc.description == "Document and receipt management"
    # Host 8103 — 8080 is llama-swap's, 8090 bifrost's, 8102 vaultwarden's.
    assert svc.config.listen_port == 8103
    assert svc.listen_address == "0.0.0.0:8103"
    # The image's own HEALTHCHECK curls "/"; the frontend answers 302 -> 200.
    assert svc.config.health_probe_path == "/"
    assert svc.ui_panels == ("service_info", "container_info", "log_tail", "configure")


def test_paperless_is_compose_service(tmp_path: Path) -> None:
    """Paperless-ngx is a compose-kind service, not docker-kind.

    Upstream's stack is webserver + postgres + valkey broker; the broker is
    mandatory (the image's init-wait-for-redis exits the container when it
    cannot reach PAPERLESS_REDIS), so the single-container template cannot
    express it.
    """
    svc = _load_paperless(tmp_path)
    assert isinstance(svc, ComposeService)
    assert not isinstance(svc, DockerService)


def test_paperless_compose_config_fields(tmp_path: Path) -> None:
    """Compose-specific fields are wired correctly."""
    svc = _load_paperless(tmp_path)
    assert svc.config.compose_version == "3.8"
    assert svc.config.listen_host == "0.0.0.0"
    assert svc.config.health_probe_path == "/"
    # Every image of the stack is declared — each gets a version picker.
    repos = {img.repo for img in svc.config.images}
    assert repos == {"ghcr.io/paperless-ngx/paperless-ngx", "postgres", "valkey/valkey"}


def test_paperless_compose_template_resolves_placeholders(tmp_path: Path) -> None:
    """The compose template has had every $placeholder resolved by the loader.

    Only the image markers survive the load pass — they are deliberately
    kept for render-time substitution (the recorded version selection is not
    known until the GUI changes it).
    """
    svc = _load_paperless(tmp_path)
    template = svc.config.compose_template
    assert "$state_dir" not in template
    assert "$data_dir" not in template
    assert "$options." not in template
    assert "$images.paperless" in template
    assert "$images.paperless-db" in template
    assert "$images.paperless-broker" in template
    # The port option is resolved at load time, so probe and container agree.
    assert "0.0.0.0:8103:8000" in template

    rendered = svc._rendered_template()
    assert "$images." not in rendered
    assert "$options." not in rendered
    assert "$state_dir" not in rendered
    assert "image: ghcr.io/paperless-ngx/paperless-ngx:latest" in rendered
    assert "image: postgres:18-alpine" in rendered
    assert "image: valkey/valkey:9-alpine" in rendered


def test_paperless_mounts_live_only_in_the_compose_template(tmp_path: Path) -> None:
    """Every mount is declared once — in the template, not in a second block.

    The compose kind renders the template verbatim, so a top-level
    ``volumes:`` block would never reach docker-compose.yml: it would only
    feed the framework's host-dir pre-creation. The spec must not carry
    that dead second declaration; the mounts come from the template alone.
    """
    ctx = service_ctx(tmp_path, name="paperless")
    svc = load_service_spec(_DECLARATIVE_DIR / "paperless.yaml", ctx=ctx)
    assert isinstance(svc, ComposeService)
    assert svc.config.extra_volumes == {}

    rendered = svc._rendered_template()
    # The webserver's five mounts, the db's and the broker's.
    assert f"{ctx.data_dir / 'data'}:/usr/src/paperless/data" in rendered
    assert f"{ctx.data_dir / 'media'}:/usr/src/paperless/media" in rendered
    assert f"{ctx.data_dir / 'export'}:/usr/src/paperless/export" in rendered
    assert (
        f"{ctx.media_vault_path / 'paperless' / 'consume'}:/usr/src/paperless/consume" in rendered
    )
    assert f"{ctx.state_dir / 'secret_key'}:/usr/src/paperless/secret_key:ro" in rendered
    # postgres 18 moved PGDATA under /var/lib/postgresql/18/docker, so the
    # mount is the PARENT dir (upstream's compose does the same).
    assert f"{ctx.data_dir / 'db'}:/var/lib/postgresql" in rendered
    assert f"{ctx.data_dir / 'redis'}:/data" in rendered


def test_paperless_runtime_port_follows_option(tmp_path: Path) -> None:
    """config.listen_port tracks options.listen_port — single source of truth.

    The health probe and web UI endpoint use config.listen_port; the compose
    file binds options.listen_port. They must be the same value, including
    when the user overrides the option.
    """
    svc = _load_paperless(tmp_path)
    assert svc.config.listen_port == 8103

    svc2 = load_service_spec(
        _DECLARATIVE_DIR / "paperless.yaml",
        ctx=service_ctx(tmp_path, name="paperless", options={"listen_port": 8104}),
    )
    assert isinstance(svc2, ComposeService)
    assert svc2.config.listen_port == 8104
    assert "0.0.0.0:8104:8000" in svc2.config.compose_template


def test_paperless_secret_key_hook_is_persistent(tmp_path: Path) -> None:
    """The signing secret is generated once, kept at 0600, and reused.

    paperless refuses to start without a valid PAPERLESS_SECRET_KEY, and the
    key signs every session — so it must not change between restarts. The
    file is mounted read-only into the container and read by the image's
    own PAPERLESS_*_FILE mechanism, so a trailing newline would break it.
    """
    ctx = service_ctx(tmp_path, name="paperless")
    svc = load_service_spec(_DECLARATIVE_DIR / "paperless.yaml", ctx=ctx)
    assert isinstance(svc, ComposeService)
    hooks = list(svc.config.pre_start_hooks)
    assert len(hooks) == 1
    assert hooks[0]["kind"] == "ensure_persistent_token"
    assert hooks[0]["target"] == str(ctx.state_dir / "secret_key")
    assert hooks[0]["mode"] == "0o600"

    hook_ctx = PreStartHookContext(service=svc, state_dir=ctx.state_dir, data_dir=ctx.data_dir)
    run_hooks(hooks, hook_ctx)
    secret_file = ctx.state_dir / "secret_key"
    generated = secret_file.read_text()
    assert re.fullmatch(r"[0-9a-f]{64}", generated)
    assert not generated.endswith("\n")
    assert secret_file.stat().st_mode & 0o777 == 0o600

    # A restart reuses the same secret.
    run_hooks(hooks, hook_ctx)
    assert secret_file.read_text() == generated


def test_paperless_images_are_real_installables(tmp_path: Path) -> None:
    """Every declared image is a real DockerImageInstall — registry tags.

    All three images of the stack are declared, so all three are versionable
    and each gets its own installable.
    """
    from genesis_worker.utils.services.docker_service import DockerImageInstall

    svc = _load_paperless(tmp_path)
    installables = svc.installs()
    assert len(installables) == 3
    assert all(isinstance(i, DockerImageInstall) for i in installables)
    typed_installables = cast(list[DockerImageInstall], installables)
    refs = {i.image_ref for i in typed_installables}
    assert refs == {
        "ghcr.io/paperless-ngx/paperless-ngx:latest",
        "postgres:18-alpine",
        "valkey/valkey:9-alpine",
    }
    for i in typed_installables:
        assert i.installed_version() in (None, i.image_ref.split(":", 1)[1])


def test_paperless_admin_bootstrap_is_off_by_default(tmp_path: Path) -> None:
    """No superuser is auto-created unless the operator asks for one.

    Upstream's manage_superuser treats an empty PAPERLESS_ADMIN_PASSWORD as
    a valid password, so a user name without a password would create a
    superuser with an empty one. Both options therefore default to empty:
    the web UI's first-run wizard creates the account instead.
    """
    svc = _load_paperless(tmp_path)
    assert svc.options.admin_user == ""  # type: ignore[attr-defined]
    assert svc.options.admin_password == ""  # type: ignore[attr-defined]
    rendered = svc._rendered_template()
    assert 'PAPERLESS_ADMIN_USER: ""' in rendered
    assert 'PAPERLESS_ADMIN_PASSWORD: ""' in rendered


# --- immich-specific ---------------------------------------------------------


def _load_immich(tmp_path: Path, **options: object) -> ComposeService:
    ctx = service_ctx(tmp_path, name="immich", options=dict(options))
    svc = load_service_spec(_DECLARATIVE_DIR / "immich.yaml", ctx=ctx)
    assert isinstance(svc, ComposeService)
    return svc


def test_immich_identity(tmp_path: Path) -> None:
    """Immich's identity / category / description match the spec's surface."""
    svc = _load_immich(tmp_path)
    assert svc.name == "immich"
    assert svc.display_name == "Immich"
    assert svc.category.value == "media"
    assert svc.description == "Self-hosted photo and video library"
    # Host 8104 — 8100-8103 are taken by other shipped services.
    assert svc.config.listen_port == 8104
    assert svc.listen_address == "0.0.0.0:8104"
    # The web app's root answers 200; it is also the "Open Web UI" target.
    assert svc.config.health_probe_path == "/"


def test_immich_is_compose_service(tmp_path: Path) -> None:
    """Immich is a compose-kind service, not docker-kind.

    Upstream's stack is four containers: the server (API + workers), the
    machine-learning container, redis and postgres. The single-container
    template cannot express the service DNS the server resolves its
    dependencies by.
    """
    svc = _load_immich(tmp_path)
    assert isinstance(svc, ComposeService)
    assert not isinstance(svc, DockerService)


def test_immich_declares_every_stack_image(tmp_path: Path) -> None:
    """Every image the stack runs is declared, with its default tag."""
    svc = _load_immich(tmp_path)
    declared = {img.name: (img.repo, img.default_tag) for img in svc.config.images}
    assert declared == {
        "immich-server": ("ghcr.io/immich-app/immich-server", "v3"),
        "immich-machine-learning": ("ghcr.io/immich-app/immich-machine-learning", "v3"),
        "redis": ("valkey/valkey", "9"),
        "database": ("ghcr.io/immich-app/postgres", "14-vectorchord0.4.3-pgvectors0.2.0"),
    }


def test_immich_compose_template_resolves_placeholders(tmp_path: Path) -> None:
    """The compose template has had every $placeholder resolved by the loader.

    Only the image markers survive the load pass — they are deliberately
    kept for render-time substitution (the recorded version selection is
    not known until the GUI changes it).
    """
    svc = _load_immich(tmp_path)
    template = svc.config.compose_template
    assert "$state_dir" not in template
    assert "$data_dir" not in template
    assert "$options." not in template
    for marker in (
        "$images.immich-server",
        "$images.immich-machine-learning",
        "$images.redis",
        "$images.database",
    ):
        assert marker in template

    rendered = svc._rendered_template()
    assert "$images." not in rendered
    assert "$options." not in rendered
    assert "image: ghcr.io/immich-app/immich-server:v3" in rendered
    assert "image: ghcr.io/immich-app/immich-machine-learning:v3" in rendered
    assert "image: valkey/valkey:9" in rendered
    assert "image: ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0" in rendered


def test_immich_service_names_match_the_upstream_defaults(tmp_path: Path) -> None:
    """The compose service names are upstream's — they are the contract.

    immich-server finds its dependencies by compose service name, through
    upstream's own defaults (DB_HOSTNAME -> "database", REDIS_HOSTNAME ->
    "redis", the ML URL -> "http://immich-machine-learning:3003"). Renaming
    a service here breaks the stack silently.
    """
    svc = _load_immich(tmp_path)
    document = yaml.safe_load(svc.config.compose_template)
    assert set(document["services"]) == {
        "immich-server",
        "immich-machine-learning",
        "redis",
        "database",
    }
    server_env = document["services"]["immich-server"]["environment"]
    assert server_env["DB_HOSTNAME"] == "database"
    assert server_env["REDIS_HOSTNAME"] == "redis"
    assert server_env["DB_PORT"] == "5432"
    assert server_env["REDIS_PORT"] == "6379"


def test_immich_mounts_the_media_vault_read_only(tmp_path: Path) -> None:
    """The media vault is the external library, mounted read-only.

    Immich has no declarative way to create an external library — it is a
    database row the operator creates once in the admin UI — so the mount
    is the whole integration: the photos PhotoPrism indexes are the photos
    Immich sees.
    """
    ctx = service_ctx(tmp_path, name="immich")
    svc = load_service_spec(_DECLARATIVE_DIR / "immich.yaml", ctx=ctx)
    assert isinstance(svc, ComposeService)
    rendered = svc._rendered_template()
    assert f'"{ctx.media_vault_path}:/external-library:ro"' in rendered
    assert ":rw" not in rendered


def test_immich_owns_its_own_storage_under_the_data_dir(tmp_path: Path) -> None:
    """Immich's own storage, the ML model cache and the database live in the data dir.

    The vault is the library; the data dir is the service's scratch space —
    the same split PhotoPrism makes (its state in $data_dir/storage, the
    indexed source mounted at /photoprism/originals).
    """
    ctx = service_ctx(tmp_path, name="immich")
    svc = load_service_spec(_DECLARATIVE_DIR / "immich.yaml", ctx=ctx)
    assert isinstance(svc, ComposeService)
    rendered = svc._rendered_template()
    assert f"{ctx.data_dir / 'data'}:/data" in rendered
    assert f"{ctx.data_dir / 'ml-cache'}:/cache" in rendered
    # The postgres image's PGDATA is /var/lib/postgresql/data, so the
    # cluster lives at the mount root.
    assert f"{ctx.data_dir / 'db'}:/var/lib/postgresql/data" in rendered


def test_immich_publishes_the_server_port_only(tmp_path: Path) -> None:
    """Only the server is published; the database and the queue stay internal."""
    svc = _load_immich(tmp_path)
    document = yaml.safe_load(svc.config.compose_template)
    services = document["services"]
    assert services["immich-server"]["ports"] == ["0.0.0.0:8104:2283"]
    assert "ports" not in services["immich-machine-learning"]
    assert "ports" not in services["redis"]
    assert "ports" not in services["database"]


def test_immich_runtime_port_follows_the_option(tmp_path: Path) -> None:
    """config.listen_port tracks options.listen_port — single source of truth.

    The health probe and the web UI endpoint use config.listen_port; the
    compose file binds options.listen_port. They must be the same value,
    including when the user overrides the option.
    """
    svc = _load_immich(tmp_path)
    assert svc.config.listen_port == 8104

    svc2 = _load_immich(tmp_path, listen_port=8105)
    assert svc2.config.listen_port == 8105
    assert '"0.0.0.0:8105:2283"' in svc2.config.compose_template


def test_immich_db_password_reaches_both_sides(tmp_path: Path) -> None:
    """The server and the database agree on the password, the user and the name."""
    svc = _load_immich(tmp_path, db_password="s3cretpass")
    document = yaml.safe_load(svc.config.compose_template)
    server_env = document["services"]["immich-server"]["environment"]
    db_env = document["services"]["database"]["environment"]
    assert server_env["DB_PASSWORD"] == db_env["POSTGRES_PASSWORD"] == "s3cretpass"
    assert server_env["DB_USERNAME"] == db_env["POSTGRES_USER"]
    assert server_env["DB_DATABASE_NAME"] == db_env["POSTGRES_DB"]


def test_immich_trusted_proxies_default_is_empty(tmp_path: Path) -> None:
    """The trusted-proxy list is empty by default — upstream reads "" as unset.

    Upstream's env schema turns an empty string into "not set", so immich
    falls back to its own default (link-local + unique-local). A set value
    reaches the template.
    """
    svc = _load_immich(tmp_path)
    assert svc.options.trusted_proxies == ""  # type: ignore[attr-defined]
    assert 'IMMICH_TRUSTED_PROXIES: ""' in svc._rendered_template()

    svc2 = _load_immich(tmp_path, trusted_proxies="100.64.0.0/10")
    assert 'IMMICH_TRUSTED_PROXIES: "100.64.0.0/10"' in svc2._rendered_template()


def test_immich_images_are_real_installables(tmp_path: Path) -> None:
    """Every declared image is a real DockerImageInstall — registry tags.

    All four images of the stack are declared, so all four are versionable
    and the Status page's Install button pulls the whole stack (ADR-049).
    """
    from genesis_worker.utils.services.docker_service import DockerImageInstall

    svc = _load_immich(tmp_path)
    installables = svc.installs()
    assert len(installables) == 4
    assert all(isinstance(i, DockerImageInstall) for i in installables)
    typed_installables = cast(list[DockerImageInstall], installables)
    refs = {i.image_ref for i in typed_installables}
    assert refs == {
        "ghcr.io/immich-app/immich-server:v3",
        "ghcr.io/immich-app/immich-machine-learning:v3",
        "valkey/valkey:9",
        "ghcr.io/immich-app/postgres:14-vectorchord0.4.3-pgvectors0.2.0",
    }
    for i in typed_installables:
        assert i.installed_version() in (None, i.image_ref.split(":", 1)[1])


def test_immich_options_have_configure_panel(tmp_path: Path) -> None:
    """Immich declares an ``options:`` block so ``configure`` auto-includes (ADR-036)."""
    ctx = service_ctx(tmp_path, name="immich")
    svc = _load_immich(tmp_path)
    assert svc.options.listen_port == 8104  # type: ignore[attr-defined]
    # The vault option carries the media-vault marker; the loader resolves
    # it against the context when the template is rendered.
    assert svc.options.media_dir == Path("$media_vault_path")  # type: ignore[attr-defined]
    assert f"{ctx.media_vault_path}:/external-library:ro" in svc._rendered_template()
    assert svc.options.tz == "UTC"  # type: ignore[attr-defined]
    assert svc.options.trusted_proxies == ""  # type: ignore[attr-defined]
    assert svc.options.db_name == "immich"  # type: ignore[attr-defined]
    assert svc.options.db_user == "postgres"  # type: ignore[attr-defined]
    assert svc.options.db_password == "changeme"  # type: ignore[attr-defined]
    assert "configure" in svc.ui_panels


def test_immich_is_available_reflects_the_four_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """is_available() reflects whether all images in the compose file are present."""
    monkeypatch.setattr(
        "genesis_worker.utils.process.docker.DockerContainer.image_present",
        staticmethod(lambda image: True),
    )
    assert _load_immich(tmp_path).is_available() is True

    monkeypatch.setattr(
        "genesis_worker.utils.process.docker.DockerContainer.image_present",
        staticmethod(lambda image: False),
    )
    assert _load_immich(tmp_path).is_available() is False


# --- the compose load-time guard (ADR-049) ---------------------------------


def _compose_spec_payload(**overrides: object) -> dict:
    payload = {
        "version": 1,
        "kind": "compose",
        "name": "demo",
        "display_name": "Demo",
        "description": "demo service",
        "category": "utility",
        "capabilities": {
            "can_generate_config": False,
            "can_export_for_agent": False,
            "can_serve_llm": False,
            "can_serve_image": False,
            "can_train_models": False,
            "has_web_ui": True,
            "can_install": True,
        },
        "resource_estimate": {
            "vram_bytes_typical": 0,
            "vram_bytes_min": 0,
            "cpu_cores_recommended": 1,
        },
        "compose_template": ('version: "3.8"\nservices:\n  app:\n    image: $images.app\n'),
        "images": [{"name": "app", "repo": "example/app", "default_tag": "latest"}],
    }
    payload.update(overrides)
    return payload


def test_a_compose_template_image_must_be_declared(tmp_path: Path) -> None:
    """An undeclared template image is rejected at load time.

    The availability check reads the template's images, the install axis is
    built from the declared ones — an undeclared image would leave the
    service uninstallable from the UI, forever and silently.
    """
    path = tmp_path / "demo.yaml"
    path.write_text(
        yaml.safe_dump(
            _compose_spec_payload(
                compose_template=(
                    'version: "3.8"\n'
                    "services:\n"
                    "  app:\n"
                    "    image: $images.app\n"
                    "  cache:\n"
                    "    image: redis:7\n"
                )
            )
        )
    )
    with pytest.raises(ValueError, match="redis:7"):
        load_service_spec(path, ctx=service_ctx(tmp_path, name="demo"))


def test_a_compose_template_image_must_be_an_images_marker(tmp_path: Path) -> None:
    """A literal image line is rejected too — every image gets a version picker."""
    path = tmp_path / "demo.yaml"
    path.write_text(
        yaml.safe_dump(
            _compose_spec_payload(
                compose_template=(
                    'version: "3.8"\nservices:\n  app:\n    image: example/app:latest\n'
                )
            )
        )
    )
    with pytest.raises(ValueError, match="if it's in the template, it's declared here"):
        load_service_spec(path, ctx=service_ctx(tmp_path, name="demo"))


def test_a_compose_template_with_declared_images_loads(tmp_path: Path) -> None:
    """The guard accepts the shape it demands."""
    path = tmp_path / "demo.yaml"
    path.write_text(yaml.safe_dump(_compose_spec_payload()))
    svc = load_service_spec(path, ctx=service_ctx(tmp_path, name="demo"))
    assert isinstance(svc, ComposeService)


# --- the auto-port adopters (ADR-043) --------------------------------------


def test_metube_asks_the_framework_for_its_host_port(tmp_path: Path) -> None:
    """MeTube's port is allocated, not hand-picked (ADR-043)."""
    svc = _load_spec("metube.yaml", tmp_path)
    assert svc.config.listen_port == "$auto_port.listen"
    assert svc.declared_port_markers() == ("listen",)
    assert svc.declared_host_port() is None
    assert svc.effective_host_port() is None  # not started yet


def test_genesis_productivity_asks_for_two_ports(tmp_path: Path) -> None:
    """The productivity stack publishes two ports — both pinned (ADR-045).

    Clients hard-code them (the genesis CLI token stores point at
    ``http://p3:8765``; the UI is bookmarked at ``:3000``), so the spec
    declares them instead of asking the framework for one.

    The **primary** port is the FastAPI's 8765: the SPA is served by the
    API (ADR-037), so that is the service's web UI endpoint and the
    framework's runtime port. The Streamlit surface on 3000 is frozen
    and deprecated, and is the service's second port.
    """
    svc = load_service_spec(
        _DECLARATIVE_DIR / "genesis-productivity.yaml",
        ctx=service_ctx(tmp_path, name="genesis-productivity"),
    )
    assert isinstance(svc, ComposeService)
    assert svc.config.listen_port == 8765
    assert svc.declared_port_markers() == ()
    assert svc.declared_host_port() == 8765
    assert svc.effective_host_port() == 8765
    # The template publishes both fixed ports.
    assert '"0.0.0.0:3000:3000"' in svc.config.compose_template
    assert '"0.0.0.0:8765:8765"' in svc.config.compose_template
    assert "$auto_port." not in svc.config.compose_template


def test_the_adopters_adopt_their_published_ports(tmp_path: Path, monkeypatch) -> None:
    """A running container's published port is adopted, not reallocated."""
    from genesis_worker.registries import ServiceRegistry
    from genesis_worker.settings import PathsSettings, Settings
    from genesis_worker.utils.process.docker import ContainerPortBinding

    monkeypatch.setattr(
        "genesis_worker.registries.container_port_bindings",
        lambda: [
            ContainerPortBinding(
                name="metube",
                host_ports=(8098,),
                running=True,
                port_map=((8081, 8098),),
            )
        ],
    )
    settings = Settings(paths=PathsSettings(state_dir=tmp_path / "state"))
    ServiceRegistry(settings)
    data = yaml.safe_load((tmp_path / "state" / "port_allocations.yaml").read_text())
    assert data == {"allocations": {"metube": {"listen": 8098}}}


# --- declared ports and canonical names (ADR-051) ---------------------------


_CANONICAL_SINGLE_PORT_SPECS = {
    "ntfy.yaml": "ntfy",
    "bifrost.yaml": "bifrost",
    "prometheus.yaml": "prometheus",
    "freshrss.yaml": "freshrss",
    "crawl4ai.yaml": "crawl4ai",
}


@pytest.mark.parametrize("spec_name,label", sorted(_CANONICAL_SINGLE_PORT_SPECS.items()))
def test_single_port_specs_declare_their_canonical_name(
    spec_name: str, label: str, tmp_path: Path
) -> None:
    """The cluster-wide services declare their canonical label.

    They stay on the legacy single-port form: no ``ports:`` block, so
    their derived hostnames do not change.
    """
    svc = _load_spec(spec_name, tmp_path)
    assert svc.canonical_name() == label
    assert svc.config.ports == ()
    assert len(svc.service_ports()) == 1
    assert svc.service_ports()[0].label is None


def test_genesis_productivity_declares_its_ports_and_canonical_name(tmp_path: Path) -> None:
    """The productivity stack declares both of its ports (ADR-051).

    The primary port is the SPA's: the SPA is served by the FastAPI
    (ADR-037), so the canonical name points at it. The frozen Streamlit
    surface is the second port, under its own role label.
    """
    svc = load_service_spec(
        _DECLARATIVE_DIR / "genesis-productivity.yaml",
        ctx=service_ctx(tmp_path, name="genesis-productivity"),
    )
    assert isinstance(svc, ComposeService)
    assert svc.canonical_name() == "genesis"
    assert [(port.label, port.primary, port.host) for port in svc.config.ports] == [
        ("ui", True, 8765),
        ("legacy", False, 3000),
    ]
    # The allocator keeps off both fixed ports.
    assert set(svc.declared_host_ports()) == {3000, 8765}


# --- the productivity container's identity (ADR-056) ------------------------


def _productivity_template(tmp_path: Path, *, base_domain: str | None) -> dict:
    """The rendered compose template of the productivity stack."""
    svc = load_service_spec(
        _DECLARATIVE_DIR / "genesis-productivity.yaml",
        ctx=service_ctx(
            tmp_path,
            name="genesis-productivity",
            base_domain=base_domain,
            host_info=HostInfo(
                hostname="p3.local",
                os="Linux",
                arch="x86_64",
                python="3.11.7",
                uptime_s=None,
                public_ip=None,
                tailscale_ip=None,
            ),
        ),
    )
    assert isinstance(svc, ComposeService)
    document = yaml.safe_load(svc.config.compose_template)
    assert isinstance(document, dict)
    return cast(dict, document)


def test_genesis_productivity_container_carries_the_host_name(tmp_path: Path) -> None:
    """The container's hostname is the worker's — a stable ntfy topic (ADR-056)."""
    document = _productivity_template(tmp_path, base_domain="cluster.example.com")
    app = document["services"]["app"]
    assert app["hostname"] == "p3"


def test_genesis_productivity_ntfy_url_follows_the_base_domain(tmp_path: Path) -> None:
    """The ntfy URL points at the cluster's ntfy server."""
    document = _productivity_template(tmp_path, base_domain="cluster.example.com")
    app = document["services"]["app"]
    assert app["environment"]["GENESIS__NTFY__URL"] == "https://ntfy.cluster.example.com"


def test_genesis_productivity_ntfy_url_falls_back_when_the_domain_is_unset(
    tmp_path: Path,
) -> None:
    """No base domain — a visibly wrong URL rather than a wrong host (ADR-056)."""
    document = _productivity_template(tmp_path, base_domain=None)
    app = document["services"]["app"]
    assert app["environment"]["GENESIS__NTFY__URL"] == "https://ntfy.no-base-domain"


def test_genesis_agent_context_declares_its_ports_and_canonical_name(tmp_path: Path) -> None:
    """The agent-context stack declares both of its ports (ADR-051)."""
    svc = load_service_spec(
        _DECLARATIVE_DIR / "genesis-agent-context.yaml",
        ctx=service_ctx(tmp_path, name="genesis-agent-context"),
    )
    assert isinstance(svc, ComposeService)
    assert svc.canonical_name() == "gac"
    assert [(port.label, port.primary, port.host) for port in svc.config.ports] == [
        ("ui", True, 3001),
        ("api", False, 8766),
    ]
    assert svc.declared_host_ports() == (3001, 8766)


# --- the ACME credential's variable name (ADR-058) --------------------------


def _traefik_spec(tmp_path: Path) -> ComposeService:
    svc = load_service_spec(
        _DECLARATIVE_DIR / "traefik.yaml",
        ctx=service_ctx(tmp_path, name="traefik"),
    )
    assert isinstance(svc, ComposeService)
    return svc


def test_traefik_declares_the_acme_credential_env_option(tmp_path: Path) -> None:
    """The credential's variable name is an ordinary string option (ADR-058)."""
    svc = _traefik_spec(tmp_path)
    spec = svc.config.option_specs["dns_credential_env"]
    assert spec.type == "string"
    assert spec.default == "GODADDYV3_PERSONAL_ACCESS_TOKEN"
    assert spec.ui_label == "ACME credential env var"
    assert spec.ui_group == "TLS"
    assert svc.options.dns_credential_env == "GODADDYV3_PERSONAL_ACCESS_TOKEN"  # type: ignore[attr-defined]


def test_the_credential_env_hint_lists_the_names_lego_reads(tmp_path: Path) -> None:
    """The hint carries the verified names — not the ones the brief guessed.

    Lego reads ``CLOUDFLARE_DNS_API_TOKEN``; there is no
    ``CLOUDFLARE_API_TOKEN``. A hint with the wrong names would
    reproduce the very failure this option fixes.
    """
    help_text = _traefik_spec(tmp_path).config.option_specs["dns_credential_env"].ui_help
    for name in (
        "GODADDYV3_PERSONAL_ACCESS_TOKEN",
        "CLOUDFLARE_DNS_API_TOKEN",
        "DO_AUTH_TOKEN",
        "GANDI_API_KEY",
        "LINODE_TOKEN",
        "VULTR_API_KEY",
    ):
        assert name in help_text
    assert "CLOUDFLARE_API_TOKEN" not in help_text


def test_the_provider_help_lists_the_providers_one_credential_can_serve(tmp_path: Path) -> None:
    """One credential field, so the list names the single-token providers.

    ``azure`` is not a Lego provider name (it is ``azuredns``), and
    ``route53`` / ``ovh`` / ``azuredns`` need more than one credential
    value — a single token field cannot serve them.
    """
    help_text = _traefik_spec(tmp_path).config.option_specs["dns_provider"].ui_help
    for provider in ("godaddyv3", "cloudflare", "digitalocean", "gandi", "linode", "vultr"):
        assert provider in help_text
    for provider in ("azure", "route53", "ovh"):
        assert provider not in help_text
