"""Llama-swap inference service."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from ...contracts import (
    Catalog,
    ComputeDevice,
    HostInfo,
    InferenceService,
    ServiceCapabilities,
    ServiceCategory,
    ServiceContext,
    ServiceInstall,
    ServiceResourceEstimate,
    ServiceStatus,
    StartResult,
    StopResult,
    UiPage,
)
from ...utils.acquire import fetch_latest_release
from ...utils.installables import (
    DockerImageRecord,
    InstallableRecord,
    InstallDirs,
    ReleaseCandidate,
)
from . import lifecycle
from .engines import (
    UnknownEngineType,
    engine_acquisition_kinds,
    engine_module,
    engine_types_for_kind,
)
from .engines.base import Deployment, EngineIdentity, EngineOption
from .engines.llama_server import LlamaServerEngine
from .engines.radiance import RADIANCE_INSTALLABLE_NAME
from .engines.selection import select_engine_option
from .export_pi_config import build_provider_from_configs, write_models_json
from .generate_config import (
    BuildOptions,
    EvaluatedConfig,
    EvaluationReport,
    build_config,
    evaluate_all_report,
    read_generated_at,
    write_config,
)
from .installables import (
    candidate_assets,
    load_seed_records,
    parse_repo_url,
)
from .options import LlamaSwapOptions
from .overrides import OverridesStore
from .recipes import BUNDLED_RECIPES_PATH, Recipe, Recipes, RecipesOverlayStore, RecipesStore
from .record_store import RecordStore

# The engine the pre-registry path is about: the operator's own
# hand-built llama-server, which is not one of the managed engine
# options. The legacy variant setting is that engine's choice.
LEGACY_ENGINE_TYPE = LlamaServerEngine.engine_type


class LlamaSwapService(InferenceService):
    """Inference service for llama-swap."""

    name = "llama_swap"
    display_name = "llama-swap"

    def __init__(self, ctx: ServiceContext) -> None:
        super().__init__(ctx)
        self._seeds = load_seed_records()
        self._installable_records_error: str | None = None
        try:
            opts = LlamaSwapOptions(**ctx.options)
        except ValidationError as exc:
            if not any(error.get("loc", ("",))[0] == "installables" for error in exc.errors()):
                raise
            clean_options = {
                key: value for key, value in ctx.options.items() if key != "installables"
            }
            opts = LlamaSwapOptions(**clean_options)
            self._installable_records_error = str(exc)
        self._options = opts
        self._deprecations: list[str] = []
        if "radiance" in ctx.options:
            self._deprecations.append(
                "the 'radiance' option slice is deprecated; use 'engines.radiance' instead"
            )

        self._config_path = opts.config_path or ctx.data_dir / "config.yaml"
        self._bundled_recipes_path = BUNDLED_RECIPES_PATH
        self._override_recipes_path = opts.recipes_path or self._config_path.parent / "recipes.yaml"
        self._overrides_path = self._config_path.parent / "overrides.yaml"
        self._log_file = opts.log_file or ctx.log_dir / "llama-swap.log"

        self._recipes = RecipesStore([self._bundled_recipes_path, self._override_recipes_path])
        self._recipes_overlay = RecipesOverlayStore(self._override_recipes_path)
        self._overrides = OverridesStore(self._overrides_path)

        self._store = RecordStore(
            self._seeds,
            dirs=InstallDirs(
                data_dir=ctx.data_dir,
                cache_dir=ctx.cache_dir,
                state_dir=ctx.state_dir,
            ),
            secrets=ctx.secrets,
            engine_types=engine_acquisition_kinds(),
        )
        self._store.load_user(list(opts.installables))
        if self._store.error is not None:
            self._installable_records_error = self._store.error
            self._options.installables = []
        else:
            self._options.installables = list(self._store.user_records)
        self._github_token = ctx.secrets.get("github_token")

    def is_available(self) -> bool:
        primary = self.primary_installable()
        return primary is not None and primary.binary_path() is not None

    def capabilities(self) -> ServiceCapabilities:
        return ServiceCapabilities(
            can_generate_config=True,
            can_export_for_agent=True,
            can_serve_llm=True,
            can_serve_image=False,
            can_train_models=False,
            has_web_ui=True,
            can_install=True,
        )

    @property
    def category(self) -> ServiceCategory:
        return ServiceCategory.LLM

    @property
    def description(self) -> str:
        return "OpenAI-compatible LLM server"

    def installs(self) -> list[ServiceInstall]:
        return list(self._store.installables.values())

    def primary_installable(self) -> ServiceInstall | None:
        """The installable marked as primary, normally the llama-swap proxy."""
        for record in self._store.records:
            if record.enabled and record.primary:
                return self._store.installables.get(record.name)
        return None

    def installable_records(self) -> list[InstallableRecord]:
        """All merged records, including disabled overrides."""
        return self._store.records

    def user_installable_records(self) -> list[InstallableRecord]:
        """The user-owned records persisted in the service sidecar."""
        return self._store.user_records

    def engine_options(self) -> tuple[EngineOption, ...]:
        """The engine-option family: one option per enabled engine record.

        Each option carries the engine type, the selection key, the
        accelerator affinity and the identity of the artefact it runs.
        A record whose engine type is unknown is skipped: the record
        store already reports it.

        An operator's override of a seed record inherits the seed's
        engine type when it does not declare one: the override replaces
        how the artefact is acquired, not which engine runs it.
        """
        seed_engines = {record.name: record.engine for record in self._seeds}
        options: list[EngineOption] = []
        for order, record in enumerate(self._store.records):
            engine = record.engine or seed_engines.get(record.name)
            if engine is None or not record.enabled:
                continue
            try:
                module = engine_module(engine)
            except UnknownEngineType:
                continue
            installable = self._store.installables.get(record.name)
            options.append(
                EngineOption(
                    name=record.name,
                    engine_type=engine,
                    key=record.variant,
                    backend=record.backend,
                    model_kinds=module.model_kinds,
                    identity=module.resolve_identity(record, installable),
                    order=order,
                    deployment=_deployment_for(record),
                )
            )
        return tuple(options)

    def radiance_image_ref(self) -> str | None:
        """The image ref the radiance command runs.

        The radiance ``docker_image`` record's repo, with the installed tag when
        one is recorded, else the record's default tag.
        """
        for record in self.installable_records():
            if (
                record.kind != "docker_image"
                or record.name != RADIANCE_INSTALLABLE_NAME
                or not isinstance(record, DockerImageRecord)
            ):
                continue
            if not record.enabled:
                return None
            installable = next(
                (item for item in self.installs() if item.name == record.name),
                None,
            )
            tag = installable.installed_version() if installable is not None else None
            return f"{record.image}:{tag or record.default_tag}"
        return None

    def seed_installable_records(self) -> list[InstallableRecord]:
        """The bundled records beneath the user's overrides."""
        return list(self._seeds)

    @property
    def installable_records_error(self) -> str | None:
        return self._installable_records_error

    @property
    def option_deprecations(self) -> tuple[str, ...]:
        """The option settings that are deprecated, and what replaces them."""
        return tuple(self._deprecations)

    def engine_install_hint(self) -> str | None:
        """What to install when no engine option serves this host.

        The cascade names the option the hardware wants; the message says
        to install it via the Binaries page. The fallback names the
        engine, not the model kind: what the operator installs is an
        engine.
        """
        for kind in self._legacy_engine_kinds():
            selection = select_engine_option(
                model_kind=kind,
                options=self.engine_options(),
                device=self.effective_default_device,
                override_key=None,
                recipe_type=None,
                service_keys=self._service_engine_keys(),
            )
            if selection.error is None:
                continue
            if selection.option is not None:
                return selection.error
            engines = ", ".join(engine_types_for_kind(kind))
            return f"add an engine option ({engines}) via the Binaries page"
        return None

    def set_installable_records(self, user_records: list[InstallableRecord]) -> None:
        """Replace the in-memory user records and rebuild the installables."""
        self._store.set_user(user_records)
        self._options.installables = list(user_records)

    def disable_installable(self, name: str) -> None:
        """Uninstall and hide a record, leaving a disabled user override."""
        record = next((item for item in self._store.records if item.name == name), None)
        if record is None:
            raise KeyError(f"unknown installable {name!r}")
        installable = self._store.installables.get(name)
        active = self.effective_llama_server_artefact()
        if installable is not None and active is not None:
            identity = self._artefact_for_record(record)
            if identity is not None and identity.ref == active.ref:
                raise RuntimeError(
                    f"cannot disable {name!r} while it is the active llama-server "
                    "engine — select another variant first"
                )
        if installable is not None:
            self.uninstall_installable(name)
        disabled = record.model_copy(update={"enabled": False})
        overrides = {item.name: item for item in self._store.user_records}
        overrides[name] = disabled
        self.set_installable_records(list(overrides.values()))

    def list_release_candidates(self, repo_url: str) -> ReleaseCandidate:
        """Return the latest release's Linux x64 archive assets from GitHub metadata."""
        owner, repo = parse_repo_url(repo_url)
        release = fetch_latest_release(owner, repo, auth_token=self._github_token)
        tag = str(release.get("tag_name", ""))
        raw_assets = release.get("assets", [])
        assets = raw_assets if isinstance(raw_assets, list) else []
        candidates = candidate_assets(assets, tag)
        if not candidates:
            raise ValueError(
                f"latest release of {owner}/{repo} has no usable Linux x64 archive asset"
            )
        return ReleaseCandidate(repo=f"{owner}/{repo}", tag=tag, assets=tuple(candidates))

    def uninstall_installable(self, name: str, *, version: str | None = None) -> None:
        """Remove an installable's installed version. Refuses if the service is running.

        Without this guard, deleting the on-disk binary while the
        process is running is a silent no-op: the running binary was
        already exec'd into memory, so deletion succeeds, but our
        later ``start()`` call can't find the file. Refusing up front
        surfaces the conflict explicitly.
        """
        if self.is_running():
            raise RuntimeError(
                f"cannot uninstall {name!r} while {self.display_name} is running — "
                "stop the service first"
            )
        for installable in self.installs():
            if installable.name == name:
                installable.uninstall(version=version)
                return
        raise KeyError(f"unknown installable {name!r}")

    # --- llama-server variant resolution -----------------------------------
    # The framework manages three llama-server installables (cuda / cpu /
    # vulkan). The variant setting picks which one's binary the config
    # generator uses as the default. ``auto`` runs ``nvidia-smi`` to
    # decide between CUDA and the rest. ``None`` falls back to the legacy
    # ``default_binary_rel`` path.

    @property
    def llama_server_variant(self) -> str | None:
        return self._options.llama_server_variant

    def variant_keys(self) -> list[str]:
        """The selection keys the service-level choice can name.

        The legacy ``llama_server_variant`` setting is the legacy
        engine's choice, so it names that engine's records — not the
        keys of the engines that serve other model kinds.
        """
        return [
            option.key
            for option in self.engine_options()
            if option.key is not None and option.engine_type == LEGACY_ENGINE_TYPE
        ]

    def set_llama_server_variant(self, variant: str | None) -> None:
        """UI write path. ``None`` reverts to legacy fallback."""
        if variant not in (None, "auto", *self.variant_keys()):
            raise ValueError(
                f"unknown variant {variant!r}; expected auto, a record variant, or None"
            )
        self._options.llama_server_variant = variant

    # --- the service-level engine choice, per model kind ------------------
    # "For GGUF models I want the CUDA build", "for radiance models I
    # want radiance". One choice per kind, not one global choice
    # (ADR-060): the engine a kind needs is a property of the kind, and
    # the kinds do not share accelerators.

    def service_engine_keys(self) -> dict[str, str]:
        """The effective service-level engine choice, per model kind.

        The legacy ``llama_server_variant`` setting is the GGUF kind's
        choice when the per-kind map does not name one.
        """
        return self._service_engine_keys()

    def service_engine_key(self, kind: str) -> str | None:
        """The service-level engine choice for one model kind.

        ``None`` means the cascade decides: the hardware affinity picks
        the option.
        """
        return self._service_engine_keys().get(kind)

    def set_service_engine_key(self, kind: str, key: str | None) -> None:
        """UI write path: the service-level engine choice for one model kind.

        ``None`` clears the choice and leaves the decision to the
        cascade. The key must name an engine option that serves the
        kind.

        For the GGUF kind the legacy ``llama_server_variant`` setting is
        that kind's choice, so the two are kept in step: they cannot
        disagree about which option serves the GGUF models.
        """
        options = self.engine_options()
        kinds = {model_kind for option in options for model_kind in option.model_kinds}
        if kind not in kinds:
            raise ValueError(
                f"unknown model kind {kind!r}; known kinds: {', '.join(sorted(kinds))}"
            )
        keys = dict(self._options.service_engine_keys)
        if key is None:
            keys.pop(kind, None)
        else:
            if not any(option.key == key and kind in option.model_kinds for option in options):
                raise ValueError(f"no engine option {key!r} serves {kind} models")
            keys[kind] = key
        self._options.service_engine_keys = keys
        if kind in self._legacy_engine_kinds():
            self._options.llama_server_variant = "auto" if key is None else key

    # --- default GPU -------------------------------------------------------
    # Per-machine override of the variant auto-resolve. When set, the
    # matching variant binary is required and the service fails loud at
    # config-regen time if the binary is missing (ADR-039 Q3).

    @property
    def default_device(self) -> ComputeDevice | None:
        return self._options.default_device

    def set_default_device(self, device: ComputeDevice | None) -> None:
        """UI write path. ``None`` reverts to the smart auto-pick.

        When ``device`` is set and is a :class:`GpuDevice`, it must
        appear in ``self._ctx.host_info.hardware.devices`` — stale
        entries (from a previous worker run when the device was
        hot-plugged out) are rejected up front so the UI cannot
        persist a non-existent device. ``CpuDevice`` always passes
        (CPU is always available).
        """
        from ...contracts import GpuDevice

        if isinstance(device, GpuDevice) and device not in self._ctx.host_info.hardware.devices:
            raise ValueError(f"GPU {device!r} not in host_info.hardware.devices — stale snapshot?")
        self._options.default_device = device

    @property
    def effective_default_device(self) -> ComputeDevice:
        """The default device used everywhere downstream.

        Returns the persisted ``default_device`` if set, else the smart
        auto-pick from the host snapshot (NVIDIA 0 → AMD 0 → Intel 0 →
        CPU). Always returns a concrete device on a real host.
        """
        return self._options.default_device or smart_default_compute_device(
            self._ctx.host_info.hardware.devices
        )

    @property
    def host_info(self) -> HostInfo:
        """Read-through to the framework-level host snapshot.

        Exposed so UI pages can populate device dropdowns without
        reaching into the private context.
        """
        return self._ctx.host_info

    # --- always-injected cmd flags ---------------------------------------
    # The set of flags the config generator appends to every llama-server
    # cmd (kv-unified / jinja / flash-attn / checkpoint + prompt-cache
    # sizing / port + host). ``None`` means "use the framework defaults";
    # an explicit list replaces them wholesale. Same ADR-041 split as
    # comfyui's ``extra_args``: the service only updates in-memory state,
    # the UI persists through ``worker.write_service_overrides``.

    @property
    def hardcoded_flags(self) -> list[str] | None:
        return self._options.hardcoded_flags

    def set_hardcoded_flags(self, flags: list[str] | None) -> None:
        """Update ``hardcoded_flags`` in memory.

        Persistence is the UI's job: the caller writes the value to the
        per-service JSON sidecar via ``worker.write_service_overrides``.
        The in-memory update means the next config regen picks up the new
        flags without a worker restart; the sidecar write means a worker
        restart also picks them up via ``Settings.options_for``.

        Empty input normalizes to ``None`` (revert to defaults) so the
        sidecar never carries a redundant empty list.
        """
        cleaned = [f.strip() for f in (flags or []) if f and f.strip()]
        self._options.hardcoded_flags = cleaned or None  # type: ignore[assignment]

    def _default_llama_server_artefact(self) -> EngineIdentity | None:
        """The artefact the configured variant resolves to.

        A host binary for a ``github_release`` record, a container image
        for a ``docker_image`` one. ``None`` when the variant is unset
        (the legacy path: the operator's own build) or when the
        artefact is not installed.
        """
        variant = self.llama_server_variant
        if variant is None:
            return None
        if variant == "auto":
            return self._auto_resolve()
        record = self._record_for_variant(variant)
        if record is None:
            return None
        return self._artefact_for_record(record)

    def _record_for_variant(self, variant: str) -> InstallableRecord | None:
        """The enabled record whose selection key is this variant.

        Kind-agnostic: the variant may name a host binary or a
        container image.
        """
        return next(
            (
                record
                for record in self._store.records
                if record.enabled and record.variant == variant
            ),
            None,
        )

    def _artefact_for_record(self, record: InstallableRecord) -> EngineIdentity | None:
        """The artefact the record runs, if it is installed.

        The engine module resolves the identity: a binary path for a
        host-binary deployment, an image ref for a container one.
        """
        installable = self._store.installables.get(record.name)
        if installable is None:
            return None
        engine = record.engine or self._seed_engine_type(record.name)
        if engine is None:
            return None
        try:
            module = engine_module(engine)
        except UnknownEngineType:
            return None
        return module.resolve_identity(record, installable)

    def _seed_engine_type(self, name: str) -> str | None:
        """The engine type the seed record declares, if any."""
        return next((record.engine for record in self._seeds if record.name == name), None)

    def _auto_resolve(self) -> EngineIdentity | None:
        """The artefact whose backend matches the selected device."""
        backend = self.effective_default_device.variant
        for record in self._store.records:
            if not record.enabled or record.backend != backend:
                continue
            identity = self._artefact_for_record(record)
            if identity is not None:
                return identity
        raise RuntimeError(
            f"default device requires llama-server-{backend} but it is not "
            "installed — install it via the Binaries page"
        )

    def _variant_binary(self, name: str) -> str | None:
        """Look up an installed variant by its installable name."""
        for installable in self.installs():
            if installable.name == name:
                bp = installable.binary_path()
                if bp is not None:
                    return str(bp)
        return None

    def _build_options(self) -> BuildOptions:
        """Build :class:`BuildOptions` for one config generation.

        The engine options are re-resolved on every call so a newly
        installed variant is picked up on the next config regen without
        restarting the worker.
        """
        self._require_installed_engine()
        self._require_known_engine_keys()
        return BuildOptions(
            repo_root=self._ctx.repo_root,
            kv_quant_over=self._options.kv_quant_over_bytes,
            mmproj_offload_over=self._options.mmproj_offload_over_bytes,
            default_binary_rel=self._options.default_binary_rel,
            engine_options=self._generation_engine_options(),
            device=self.effective_default_device,
            hardware=self._ctx.host_info.hardware,
            service_engine_keys=self._service_engine_keys(),
            engine_knobs=self._options.engines,
            engine_extra=self._engine_extra(),
            model_dir=self._ctx.data_dir / "models",
            hardcoded_flags=(
                tuple(self._options.hardcoded_flags)
                if self._options.hardcoded_flags is not None
                else None
            ),
            health_check_timeout_s=self._options.health_check_timeout_s,
        )

    def _engine_extra(self) -> dict[str, dict[str, Any]]:
        """The per-engine-type context the service supplies.

        The radiance engine needs the image it runs and the directory its
        config file is written to; the engine owns the rest.
        """
        image_ref = self.radiance_image_ref()
        if image_ref is None:
            return {}
        return {
            "radiance": {
                "image_ref": image_ref,
                "config_dir": self._config_path.parent / "radiance",
            }
        }

    def _legacy_engine_kinds(self) -> tuple[str, ...]:
        """The model kinds the legacy engine serves.

        The legacy ``llama_server_variant`` setting is that engine's
        choice, so it stands for the kinds the engine serves — not for
        one hard-coded kind.
        """
        return engine_module(LEGACY_ENGINE_TYPE).model_kinds

    def _service_engine_keys(self) -> dict[str, str]:
        """The service-level engine choice, per model kind.

        The option slice names the selection key per kind ("for GGUF
        models I want the CUDA build"). The legacy variant setting fills
        the kinds of the legacy engine when the slice does not name
        them; ``auto`` leaves the choice to the cascade (the hardware
        affinity decides), and the legacy path names no engine option at
        all — the operator's own hand-built binary is not one of them.
        """
        keys = dict(self._options.service_engine_keys)
        variant = self._options.llama_server_variant
        if variant not in (None, "auto"):
            for kind in self._legacy_engine_kinds():
                keys.setdefault(kind, variant)
        return keys

    def engine_options_for_kind(self, kind: str) -> list[EngineOption]:
        """The engine options the config generator may choose for this kind.

        The legacy path keeps the framework-managed binaries out of the
        cascade, so the config editor does not offer an engine the
        generator would ignore.
        """
        return [
            option for option in self._generation_engine_options() if kind in option.model_kinds
        ]

    def _generation_engine_options(self) -> tuple[EngineOption, ...]:
        """The engine options the config generator may choose from.

        The legacy path (no variant setting) means the operator runs
        their own hand-built llama-server: the framework-managed
        binaries are not in play, so they do not enter the cascade. An
        explicit per-kind choice overrides that: the operator named an
        option for the kind.
        """
        options = self.engine_options()
        if self.llama_server_variant is not None:
            return options
        legacy_kinds = self._legacy_engine_kinds()
        if any(kind in self._options.service_engine_keys for kind in legacy_kinds):
            return options
        return tuple(option for option in options if option.engine_type != LEGACY_ENGINE_TYPE)

    def _require_installed_engine(self) -> None:
        """Fail loud when the service-level engine choice is not installed.

        ADR-039 Q3: a config that names a missing binary fails at model
        start, silently. The check runs before the regeneration, so the
        operator sees the error instead of a config with no models.

        The artefact may be a host binary or a container image; either
        way it has to be there.
        """
        variant = self.llama_server_variant
        if variant is None:
            return  # the legacy path: the operator's own binary
        if variant == "auto":
            # raises when the matching artefact is missing
            self._default_llama_server_artefact()
            return
        record = self._record_for_variant(variant)
        identity = self._artefact_for_record(record) if record is not None else None
        if identity is None:
            raise RuntimeError(
                f"the {variant} llama-server variant is not installed — "
                "install it via the Binaries page"
            )
        if not any(option.key == variant for option in self._generation_engine_options()):
            raise RuntimeError(
                f"the {variant} record declares no engine type — set it via the Binaries page"
            )

    def _require_known_engine_keys(self) -> None:
        """The service-level engine choice must name an engine option."""
        known = {option.key for option in self._generation_engine_options()}
        for kind, key in self._options.service_engine_keys.items():
            if key not in known:
                raise RuntimeError(
                    f"the service engine choice {key!r} for {kind} models names no engine option — "
                    "set it via the Binaries page"
                )

    def is_ready_to_serve(self, kinds: Iterable[str] | None = None) -> bool:
        """True iff the engines that serve these model kinds are ready.

        A kind is ready when the engine the cascade picks for it is
        installed — a host binary on disk, an image pulled: a config
        whose cmd names a missing artefact fails at model start. The
        legacy path (the operator's own hand-built binary) is the
        fallback for the kinds the legacy engine serves.

        ``kinds`` names the kinds to answer for. It defaults to the
        kinds this node is configured to serve: the legacy engine's
        kinds and the kinds the operator chose an engine for. A kind
        nobody configured an engine for is not asked about — the
        per-model report says which models it drops.

        The Status and Config editor gates the "Regenerate config"
        button on this so the user can't write a config whose cmd
        references a missing binary.
        """
        wanted = tuple(kinds) if kinds is not None else self._configured_kinds()
        return all(self._kind_is_ready(kind) for kind in wanted)

    def _configured_kinds(self) -> tuple[str, ...]:
        """The model kinds this node is configured to serve."""
        kinds = set(self._options.service_engine_keys)
        kinds.update(self._legacy_engine_kinds())
        return tuple(sorted(kinds))

    def _kind_is_ready(self, kind: str) -> bool:
        """Whether the engine that serves this model kind is installed."""
        selection = select_engine_option(
            model_kind=kind,
            options=self._generation_engine_options(),
            device=self.effective_default_device,
            override_key=None,
            recipe_type=None,
            service_keys=self._service_engine_keys(),
        )
        if selection.option is not None:
            return selection.option.identity is not None
        if kind in self._legacy_engine_kinds():
            return self._legacy_binary_exists()
        return False

    def _legacy_binary_exists(self) -> bool:
        legacy = self._options.default_binary_rel
        if legacy is None:
            return False
        path = Path(legacy)
        if not path.is_absolute():
            path = self._ctx.repo_root / path
        return path.is_file()

    def effective_llama_server_artefact(self) -> EngineIdentity | None:
        """The artefact the config will run: a binary path or an image ref.

        The Status page uses this to show what the config will pick.
        ``None`` when the configured variant is not installed.
        """
        try:
            return self._default_llama_server_artefact()
        except RuntimeError:
            return None

    def resource_estimate(self) -> ServiceResourceEstimate:
        return ServiceResourceEstimate(
            vram_bytes_typical=5_000_000_000,
            vram_bytes_min=2_000_000_000,
            cpu_cores_recommended=4,
        )

    # --- Lifecycle ---------------------------------------------------------

    def is_running(self) -> bool:
        return lifecycle.is_running(self._options.session_name, self._options.listen_addr)

    def tail_log(self, n_bytes: int = 8192) -> str:
        """Return the last ``n_bytes`` of the log file, or "" if missing.

        The lifecycle pipes llama-swap's stdout/stderr into the log
        file via ``tee -a``, so this is the canonical source for the
        process's console output. UI pages that want a live tail wrap
        this in a ``@st.fragment(run_every=...)``.
        """
        if not self._log_file.is_file():
            return ""
        with self._log_file.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - n_bytes))
            return f.read().decode("utf-8", errors="replace")

    def public_host(self) -> str:
        """Hostname clients should use to reach this service.

        Defaults to ``socket.gethostname()`` so the dashboard, pi-agent
        exports, and web-UI links are reachable from other machines on
        the LAN/VPN — not from ``127.0.0.1`` (which points at the calling
        machine, not the worker) and not from ``0.0.0.0`` (a bind address,
        not a connect address).
        """
        if self._options.public_host:
            return self._options.public_host
        import socket

        try:
            return socket.gethostname()
        except OSError:
            return "localhost"

    def _port(self) -> int:
        # listen_addr is "host:port" — we want the port for URL building.
        try:
            return int(self._options.listen_addr.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            return 8080

    def declared_host_port(self) -> int | None:
        """The fixed port llama-swap binds — the allocator stays off it (ADR-043)."""
        return self._port()

    def runtime_endpoint(self) -> str | None:
        """OpenAI-compatible API base URL (``/v1``). Used by pi-agent."""
        if not self.is_running():
            return None
        return f"http://{self.public_host()}:{self._port()}/v1"

    def web_ui_endpoint(self) -> str | None:
        """Web UI URL. Used by the dashboard's 'Open Web UI' button."""
        if not self.is_running():
            return None
        return f"http://{self.public_host()}:{self._port()}/"

    def start(self) -> StartResult:
        primary = self.primary_installable()
        binary = primary.binary_path() if primary is not None else None
        if binary is None:
            return StartResult(ok=False, message="llama-swap binary not installed")
        return lifecycle.start_swap(
            binary=binary,
            config=self._config_path,
            listen_addr=self._options.listen_addr,
            session_name=self._options.session_name,
            log_file=self._log_file,
            health_timeout_s=self._options.health_timeout_s,
        )

    def stop(self) -> StopResult:
        return lifecycle.stop_swap(self._options.session_name)

    def status(self) -> ServiceStatus:
        return lifecycle.status(self._options.session_name, self._options.listen_addr)

    def wait_ready(self, timeout_s: float) -> bool:
        return lifecycle.wait_ready(self._options.listen_addr, timeout_s)

    # --- Config generation -------------------------------------------------

    @property
    def config_path(self) -> Path:
        return self._config_path

    @property
    def overrides_path(self) -> Path:
        return self._overrides_path

    @property
    def recipe_sources(self) -> list[tuple[str, Path]]:
        return [
            ("bundled", self._bundled_recipes_path),
            ("override", self._override_recipes_path),
        ]

    def list_recipes(self) -> Recipes:
        return self._recipes.load()

    def reload_recipes(self) -> Recipes:
        """Re-read bundled + override recipes, refresh the in-memory store."""
        return self._recipes.reload()

    @property
    def recipe_overlay_path(self) -> Path:
        return self._override_recipes_path

    def list_recipe_overrides(self) -> dict[str, Recipe]:
        raw = self._recipes_overlay.load()
        return {name: Recipe(name=name, source="override", **body) for name, body in raw.items()}

    def save_recipe_override(self, name: str, fields: dict) -> None:
        merged = self.list_recipes()
        base = None
        if merged.default and merged.default.name == name:
            base = merged.default
        else:
            base = next((r for r in merged.matchable if r.name == name), None)
        full_body = {}
        if base is not None:
            # Build dict from base recipe excluding source/name
            full_body = base.model_dump(exclude={"source", "name"})
        full_body.update(fields)
        # Validate
        Recipe(name=name, **full_body)
        self._recipes_overlay.update_recipe(name, full_body)
        self.reload_recipes()

    def delete_recipe_override(self, name: str) -> None:
        self._recipes_overlay.delete_recipe(name)
        self.reload_recipes()

    def regenerate_config(self, catalog: Catalog) -> bool:
        options = self._build_options()
        entries = build_config(
            catalog,
            self._recipes.load(),
            overrides=self._overrides.load(),
            options=options,
        )
        return write_config(
            self._config_path,
            entries,
            root=catalog.root,
            generated_at=catalog.generated_at,
            health_check_timeout_s=options.health_check_timeout_s,
            model_dir=options.model_dir,
        )

    def last_generated_at(self) -> str | None:
        return read_generated_at(self._config_path)

    def evaluate_model_config_report(self, catalog: Catalog) -> EvaluationReport:
        """Resolve catalog entries and report the models that were skipped."""
        return evaluate_all_report(
            catalog,
            self._recipes.load(),
            overrides=self._overrides.load(),
            options=self._build_options(),
        )

    def evaluate_model_config(self, catalog: Catalog) -> dict[str, EvaluatedConfig]:
        """Resolve every catalog entry's effective config (structured).

        Walks the catalog with the same recipe + overrides as
        :meth:`regenerate_config`, but returns structured fields instead
        of writing yaml. Used by the config editor UI to render and
        edit.
        """
        return self.evaluate_model_config_report(catalog).configs

    def list_overrides(self) -> dict[str, dict]:
        return self._overrides.load()

    def save_overrides_for_entry(self, entry_id: str, fields: dict) -> None:
        """Write/clear this entry's override block. ``{}`` clears it.

        Other entries' overrides are preserved.
        """
        entries = self._overrides.load()
        if fields:
            entries[entry_id] = fields
        else:
            entries.pop(entry_id, None)
        self._overrides.save(entries)

    # --- pi-agent export ---------------------------------------------------

    def export_for_agent(
        self,
        *,
        catalog: Catalog,
        base_url: str | None = None,
        provider: str | None = None,
    ) -> dict:
        """Build the pi-agent ``models.json`` payload from structured configs.

        Runs the same evaluation pipeline that produces ``config.yaml``;
        the export reads ``ctx_size``, ``ctx_min``, mmproj presence, and
        chat-template-kwargs straight off the ``EvaluatedConfig`` rather
        than regexing the rendered cmd.

        ``provider`` names the provider the export is addressed to. Given,
        it is used verbatim and the model ids and names are prefixed with
        it — the gateway-addressed shape a cluster gateway can route.
        """
        return build_provider_from_configs(
            self.evaluate_model_config(catalog),
            base_url=base_url,
            provider=provider,
        )

    def write_agent_config(
        self, target: Path, *, catalog: Catalog, base_url: str | None = None
    ) -> bool:
        return write_models_json(target, self.export_for_agent(catalog=catalog, base_url=base_url))

    def agent_config_target(self) -> Path:
        base = os.environ.get("PI_INSTALL_DIR")
        return (Path(base) if base else Path.home() / ".pi" / "agent") / "models.json"

    def artefact(
        self,
        name: str,
        *,
        catalog: Catalog,
        params: Mapping[str, str] | None = None,
    ) -> dict | None:
        """Serve the generated pi ``models.json`` (ADR-043).

        The ``provider`` query parameter selects the gateway-addressed
        shape: the provider key is that name verbatim and the model ids
        and names carry it as a prefix. Without it the export stays
        standalone (this host's slugged key, bare model ids).
        """
        if name != "models.json":
            return None
        provider = (params or {}).get("provider", "").strip()
        return self.export_for_agent(catalog=catalog, provider=provider or None)

    @property
    def ui_pages(self) -> list[UiPage]:
        ui_dir = Path(__file__).parent / "ui"
        return [
            UiPage("Status", ":material/monitor:", ui_dir / "status.py"),
            UiPage("Binaries", ":material/inventory_2:", ui_dir / "binaries.py"),
            UiPage("Config editor", ":material/tune:", ui_dir / "config_editor.py"),
            UiPage("Recipes view", ":material/menu_book:", ui_dir / "recipes_view.py"),
            UiPage("Pi export", ":material/download:", ui_dir / "pi_export.py"),
        ]


def _deployment_for(record: InstallableRecord) -> Deployment:
    """How a record's artefact runs: the deployment follows the acquisition kind.

    A ``docker_image`` record is a container, a ``github_release`` record
    a host binary. The engine cannot acquire one way and run another, so
    the deployment is derived rather than declared (ADR-060).
    """
    return Deployment.CONTAINER if isinstance(record, DockerImageRecord) else Deployment.BINARY


def smart_default_compute_device(
    devices: tuple[ComputeDevice, ...],
) -> ComputeDevice:
    """Deterministic framework-side default device.

    Priority: NVIDIA index 0 if any NVIDIA is present, else AMD index
    0, else Intel index 0, else :class:`CpuDevice` (CPU is the
    universal fallback — always available, never "detected" by the
    collector). The collector enumerates devices in vendor order so
    ``devices[0]`` of the first matching vendor is index 0 by
    construction.
    """
    from ...contracts import CpuDevice, GpuDevice

    for vendor in ("nvidia", "amd", "intel"):
        for d in devices:
            if isinstance(d, GpuDevice) and d.vendor == vendor:
                return d
    return CpuDevice()


__all__ = ["LlamaSwapService"]
