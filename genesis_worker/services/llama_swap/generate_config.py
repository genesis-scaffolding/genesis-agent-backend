"""config.yaml generation: catalog + recipes + overrides → structured config + cmd.

This module owns the whole pipeline:

  1. :func:`walk_models` — filter LLM candidates, walk catalog, yield :class:`ModelMatch`
  2. :func:`evaluate_recipe` — resolve fields (override > recipe > default > computed),
     apply size-based fallbacks, pick the engine option, delegate the rendering to it
  3. :func:`build_entry` — assemble the llama-swap payload from the engine's command

Both the YAML writer (:func:`build_config`) and the config editor UI
(:func:`evaluate_all`) consume from this single pipeline.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ...contracts import Catalog, ComputeDevice, ModelEntry
from .engines import engine_module, engine_module_for_kind
from .engines.base import (
    Deployment,
    DetectedFileSet,
    EngineCommand,
    EngineIdentity,
    EngineModule,
    EngineOption,
    EngineRenderRequest,
    ModelKind,
    model_kind_for_file,
)
from .engines.knobs import FieldSource
from .engines.llama_server import DEFAULT_HARDCODED_FLAGS
from .engines.radiance import KvCacheDtype, RadianceSettings
from .engines.selection import EngineSelection, EngineSelectionError, select_engine_option
from .recipes import (
    BUNDLED_RECIPES_PATH,
    RadianceRecipe,
    Recipe,
    Recipes,
    recipe_engine_type,
)

# Resource policy thresholds (bytes). When a model's weight size exceeds
# one of these, the corresponding VRAM-saver flag is added. These are
# machine-dependent (would change if you swapped GPUs), not model-
# dependent, so they live in code rather than in recipes.yaml.
DEFAULT_KV_QUANT_OVER = 25_000_000_000  # add -ctk q8_0 -ctv q8_0 above this
DEFAULT_MMPROJ_OFFLOAD_OVER = 25_000_000_000  # add --no-mmproj-offload above this
DEFAULT_BINARY_REL = "vendor/llama.cpp/build/bin/llama-server"

# The payload key the sidecar files travel under. They are stripped
# before the payload is serialized: the files are written beside
# config.yaml and mounted by the engine, not named in it.
SIDECAR_KEY = "_sidecars"

# The per-model override key that names the engine option for a model.
ENGINE_OVERRIDE_KEY = "engine"


# ===========================================================================
# Types
# ===========================================================================


@dataclass(frozen=True)
class BuildOptions:
    """Per-invocation build policy. The service supplies these from its context.

    ``repo_root`` has no default on purpose: relative binary paths in recipes resolve
    against it, and a plugin cannot know where the checkout lives. The framework does.

    ``engine_options`` is the engine-option family the service resolved:
    the records that carry an engine type, with their identity (the
    binary path or the image ref) resolved. The generator picks one of
    them per model through the pure cascade
    (:func:`~genesis_worker.services.llama_swap.engines.selection.select_engine_option`).

    ``device`` is the effective service-level default device. The
    per-model cascade falls back to it when no recipe / override sets
    ``device`` explicitly (ADR-039 §3).

    ``service_engine_keys`` is the service-level engine choice, per
    model kind: the selection key the operator wants for that kind
    ("for GGUF models I want the CUDA build").

    ``engine_knobs`` is the service-level knob slice, per engine type.
    """

    repo_root: Path
    kv_quant_over: int = DEFAULT_KV_QUANT_OVER
    mmproj_offload_over: int = DEFAULT_MMPROJ_OFFLOAD_OVER
    default_binary_rel: str = DEFAULT_BINARY_REL
    engine_options: tuple[EngineOption, ...] = ()
    device: ComputeDevice | None = None
    service_engine_keys: Mapping[str, str] = field(default_factory=dict)
    engine_knobs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    # Always-injected cmd flags. ``None`` → :data:`DEFAULT_HARDCODED_FLAGS`;
    # a non-empty tuple replaces the default set wholesale. Supplied from
    # the service's ``hardcoded_flags`` option (status-page editable).
    hardcoded_flags: tuple[str, ...] | None = None
    radiance: RadianceSettings | None = None
    health_check_timeout_s: int = 60


@dataclass(frozen=True)
class EvaluatedConfig:
    """Effective config for one model: every overridable field, with provenance."""

    name: str
    entry_id: str
    matched_recipe: str | None
    binary: str
    files: DetectedFileSet

    kv_cache: str | None
    mmproj_offload: bool | None
    spec: dict[str, Any] | None
    ctx_min: int | None
    parallel: int | None
    reasoning_budget: int | None
    reasoning_budget_message: str | None
    chat_template_file: str | None
    sampling: dict[str, Any]
    chat_template_kwargs: dict[str, Any]

    provenance: dict[str, FieldSource]
    cmd: str

    extra_flags: tuple[str, ...] = ()
    # Accepted reasoning_effort values for this entry (recipe/override).
    # Engine-agnostic core metadata consumed by the pi export only;
    # ``None`` means no recorded vocabulary, the exporter applies its
    # default. Never serialised into llama-swap's config.yaml.
    reasoning_effort: list[str] | None = None
    ctx_size: int | None = None
    device: ComputeDevice | None = None
    # Env-var entries to set on the child process. Rendered by the
    # engine (it owns the device env handling). Emitted to
    # ``models.*.env`` in the YAML payload; llama-swap injects them
    # before exec'ing ``cmd`` (ADR-039 §4).
    env: tuple[str, ...] = ()
    hardcoded_flags: tuple[str, ...] = DEFAULT_HARDCODED_FLAGS
    model_kind: ModelKind = ModelKind.GGUF
    radiance: RadianceSettings | None = None
    # The radiance file this entry's command mounts: its host path and its
    # content. The file carries the tuning knobs, so it lives beside the
    # config that names it.
    radiance_config_path: Path | None = None
    radiance_config: str | None = None
    # The engine option that serves this model and where the choice came
    # from. ``None`` when no engine option serves the model's kind (the
    # legacy binary path).
    engine_selection: EngineSelection | None = None
    # The rendered llama-swap entry, as the engine produced it.
    command: EngineCommand | None = None


@dataclass(frozen=True)
class ModelEvaluationError:
    """One model skipped because its override failed validation."""

    entry_id: str
    name: str
    message: str


@dataclass(frozen=True)
class EvaluationReport:
    """Successful evaluations plus per-model validation errors."""

    configs: dict[str, EvaluatedConfig]
    errors: tuple[ModelEvaluationError, ...]


@dataclass(frozen=True)
class ModelMatch:
    """One catalog entry * one matched recipe * one weight piece - what the walker yields."""

    entry_id: str
    entry: ModelEntry
    source: str
    recipe: Recipe
    multi_match: bool
    files: DetectedFileSet
    entry_overrides: dict[str, Any] | None


# ===========================================================================
# Catalog walk helpers
# ===========================================================================


def _is_llm_candidate(entry: ModelEntry, source: str) -> bool:
    """Skip non-LLMs: image-gen / adapters / safetensors-only HF / empty."""
    if any("no model weights on disk" in n for n in entry.notes):
        return False
    if not entry.pieces:
        return False
    if source == "huggingface":
        return any(p.filename.lower().endswith((".gguf", ".rad")) for p in entry.pieces)
    return any(p.role not in ("config",) for p in entry.pieces)


def short_source_label(source: str) -> str:
    """Stable short label for entry IDs. Strip non-alphanumerics and
    lowercase, then take the first three characters.

    Deterministic across runs and over arbitrarily-named future
    sources. Historically ``"huggingface"`` and ``"lmstudio"`` had
    hand-chosen labels (``"hf"``, ``"lms"``); after ADR-011 the labels
    are derived, so they differ. That's fine — entry IDs regenerate
    on every config rebuild.
    """
    if not source:
        return "x"
    cleaned = "".join(c for c in source.lower() if c.isalnum())
    return cleaned[:3] or "x"


def detect_file_sets(entry: ModelEntry) -> list[DetectedFileSet]:
    """Return one DetectedFileSet per main weight piece in the entry.

    Each set shares the same mmproj/draft/is_mtp and has its own
    main path and piece-bytes. An entry with N weight files yields N
    file sets.
    """
    mains = [p for p in entry.pieces if p.role == "main"]
    mmprojs = [p for p in entry.pieces if p.role == "mmproj"]
    drafts = [p for p in entry.pieces if p.role == "mtp"]
    has_mtp = (
        bool(drafts)
        or "mtp" in entry.name.lower()
        or any("mtp" in p.filename.lower() for p in mains)
    )
    base = DetectedFileSet(
        main=None,
        filename="",
        mmproj=mmprojs[0].path if mmprojs else None,
        draft=drafts[0].path if drafts else None,
        is_mtp=has_mtp,
        weight_bytes=0,
    )
    return [
        DetectedFileSet(
            main=p.path,
            filename=p.filename,
            mmproj=base.mmproj,
            draft=base.draft,
            is_mtp=base.is_mtp,
            weight_bytes=p.bytes,
            model_kind=model_kind_for_file(Path(p.filename)),
        )
        for p in mains
    ]


def _resolve_binary(binary: str, repo_root: Path) -> str:
    """Relative binaries resolve against the checkout root."""
    p = Path(binary)
    if not p.is_absolute():
        p = repo_root / p
    return str(p.resolve())


def _resolve_chat_template_file(path: str) -> str:
    """Relative chat_template_file paths resolve from the bundled recipes directory.

    Absolute paths (user overrides) pass through unchanged.
    """
    p = Path(path)
    if p.is_absolute():
        return str(p)
    return str((BUNDLED_RECIPES_PATH.parent / p).resolve())


def make_entry_id(
    name: str,
    recipe: Recipe,
    *,
    multi_match: bool,
    all_ids: set[str],
    source: str,
) -> str:
    """Sanitize catalog name to YAML key. On collision: publisher prefix,
    then source suffix (hf/lms), then a numeric counter."""
    base = name.split("/", 1)[-1]
    base = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")
    if multi_match:
        suffix = recipe.name.split(".")[-1].split("-")[-1]
        base = f"{base}-{suffix}"

    if base not in all_ids:
        all_ids.add(base)
        return base

    pub = name.split("/", 1)[0] if "/" in name else ""
    pub_clean = re.sub(r"[^a-z0-9]+", "-", pub.lower()).strip("-")
    if pub_clean:
        candidate = f"{pub_clean}-{base}"
        if candidate not in all_ids:
            all_ids.add(candidate)
            return candidate

    src_short = short_source_label(source)
    candidate = f"{base}-{src_short}"
    if candidate not in all_ids:
        all_ids.add(candidate)
        return candidate

    n = 2
    while f"{base}-{n}" in all_ids:
        n += 1
    candidate = f"{base}-{n}"
    all_ids.add(candidate)
    return candidate


def make_display_name(name: str, recipe: Recipe, multi_match: bool) -> str:
    """Derive the display name shown in llama-swap UI from a piece filename.

    The input is always a piece filename (not a model name). The
    ``.gguf`` and ``.rad`` extensions are stripped if present.
    """
    base = name.split("/", 1)[-1]
    for extension in (".gguf", ".rad"):
        if base.lower().endswith(extension):
            base = base[: -len(extension)]
            break
    if multi_match:
        suffix = recipe.name.split(".")[-1].split("-")[-1]
        return f"{base} ({suffix})"
    return base


def walk_models(
    catalog: Catalog,
    recipes: Recipes,
    *,
    overrides: dict[str, dict[str, Any]] | None = None,
    binary_override: str | None = None,
    options: BuildOptions,
) -> Iterator[ModelMatch]:
    """Walk catalog with same filter as config.yaml. Yields per-model-match.

    This is the single source of truth for "which entries make it into
    config.yaml". Both :func:`build_config` (yaml writer) and
    :func:`evaluate_all` (config editor UI) iterate from this.
    """
    ovr = overrides or {}
    all_ids: set[str] = set()

    for source_key, entries_for_source in catalog.by_source().items():
        for entry in entries_for_source:
            if not _is_llm_candidate(entry, source_key):
                continue

            for file_set in detect_file_sets(entry):
                if file_set.model_kind == ModelKind.RAD and options.radiance is None:
                    continue
                resolved = recipes.resolve(entry.name, model_kind=file_set.model_kind)
                if not resolved.matched:
                    continue
                multi = len(resolved.matched) > 1
                for recipe in resolved.matched:
                    piece_name = file_set.filename
                    # Strip weight extensions so they don't become YAML-key suffixes.
                    for extension in (".gguf", ".rad"):
                        if piece_name.lower().endswith(extension):
                            piece_name = piece_name[: -len(extension)]
                            break
                    entry_id = make_entry_id(
                        piece_name,
                        recipe,
                        multi_match=multi,
                        all_ids=all_ids,
                        source=source_key,
                    )
                    yield ModelMatch(
                        entry_id=entry_id,
                        entry=entry,
                        source=source_key,
                        recipe=recipe,
                        multi_match=multi,
                        files=file_set,
                        entry_overrides=ovr.get(entry_id),
                    )


# ===========================================================================
# Field resolution (provenance)
# ===========================================================================


def _source_simple(
    ovr: dict[str, Any], recipe: Recipe, default: Recipe | None, key: str
) -> FieldSource:
    """Source for a field that resolves via override > recipe > default."""
    if key in ovr:
        return FieldSource.OVERRIDE
    val = getattr(recipe, key, None)
    if val is not None and val != {} and val != []:
        return FieldSource.RECIPE
    if default is not None:
        val = getattr(default, key, None)
        if val is not None and val != {} and val != []:
            return FieldSource.DEFAULT
    return FieldSource.COMPUTED


def _source_recipe_only(ovr: dict[str, Any], recipe: Recipe, key: str) -> FieldSource:
    """Source for fields that never fall back from recipe to default."""
    if key in ovr:
        return FieldSource.OVERRIDE
    return FieldSource.RECIPE


# ===========================================================================
# Evaluation pipeline
# ===========================================================================


def evaluate_recipe(
    recipe: Recipe,
    files: DetectedFileSet,
    *,
    entry_id: str,
    name: str,
    default_recipe: Recipe | None = None,
    binary_override: str | None = None,
    options: BuildOptions,
    overrides: dict[str, Any] | None = None,
) -> EvaluatedConfig:
    """Resolve every overridable field, apply fallbacks, render cmd.

    Llama-server precedence is ``override > recipe > default_recipe >
    computed``. Radiance precedence is ``override > recipe > service
    option``; it has no default-recipe layer. Size-based fallbacks for
    ``kv_cache`` and ``mmproj_offload`` fire here so the rendered cmd and
    the structured view never disagree.
    """
    ovr = overrides or {}

    if files.model_kind == ModelKind.RAD:
        return _evaluate_radiance_recipe(
            recipe,
            files,
            entry_id=entry_id,
            name=name,
            options=options,
            overrides=ovr,
        )

    # --- device with full cascade (override > recipe > default_recipe >
    # service default > None). The service-level default sits between
    # the recipe-default and "no pin" so it acts as the head honcho for
    # models without explicit device values. Backward-compat: read the
    # legacy ``gpu`` key as an alias for ``device`` so operators with
    # pre-refactor overrides.yaml still see their pin honoured. After
    # the yaml roundtrip, ``device`` arrives as a plain dict
    # (``{"vendor": ...}`` for GpuDevice, ``{}`` for CpuDevice); coerce
    # back to a ComputeDevice here so the engine and
    # ``EvaluatedConfig`` see a polymorphic value, not a dict.
    raw_device = ovr.get("device")
    if raw_device is None:
        raw_device = ovr.get("gpu")  # legacy alias
    if isinstance(raw_device, dict):
        from ...contracts.host import CpuDevice, GpuDevice

        if "vendor" in raw_device:
            raw_device = GpuDevice(**raw_device)
        else:
            raw_device = CpuDevice()
    device = raw_device
    if device is None:
        device = recipe.device
    if device is None and default_recipe:
        device = default_recipe.device
    if device is None:
        device = options.device

    # --- the engine option that serves this model ---
    selection = _select_engine(files.model_kind, recipe, ovr, options, device)
    if selection.error:
        raise EngineSelectionError(selection.error)
    option = selection.option
    identity = option.identity if option is not None else None

    # --- binary (5-level) ---
    binary_str = (
        ovr.get("binary")
        or recipe.binary
        or (identity.ref if identity is not None else None)
        or binary_override
        or (default_recipe.binary if default_recipe else None)
        or options.default_binary_rel
    )
    resolved_binary = _resolve_binary(binary_str, options.repo_root)
    if "binary" in ovr:
        binary_source = FieldSource.OVERRIDE
    elif recipe.binary:
        binary_source = FieldSource.RECIPE
    elif identity is not None or binary_override:
        binary_source = FieldSource.COMPUTED
    elif default_recipe and default_recipe.binary:
        binary_source = FieldSource.DEFAULT
    else:
        binary_source = FieldSource.COMPUTED

    # --- simple fields (parallel, ctx_min, etc.) ---
    parallel = ovr.get("parallel", recipe.parallel)
    if parallel is None and default_recipe:
        parallel = default_recipe.parallel

    ctx_min = ovr.get("ctx_min", recipe.ctx_min)
    if ctx_min is None and default_recipe:
        ctx_min = default_recipe.ctx_min

    ctx_size = ovr.get("ctx_size", recipe.ctx_size)
    if ctx_size is None and default_recipe:
        ctx_size = default_recipe.ctx_size

    reasoning_budget = ovr.get("reasoning_budget", recipe.reasoning_budget)
    if reasoning_budget is None and default_recipe:
        reasoning_budget = default_recipe.reasoning_budget

    reasoning_effort = ovr.get("reasoning_effort", recipe.reasoning_effort)
    if reasoning_effort is None and default_recipe:
        reasoning_effort = default_recipe.reasoning_effort

    reasoning_budget_message = ovr.get("reasoning_budget_message", recipe.reasoning_budget_message)
    if reasoning_budget_message is None and default_recipe:
        reasoning_budget_message = default_recipe.reasoning_budget_message

    chat_template_file = ovr.get("chat_template_file", recipe.chat_template_file)
    if chat_template_file is None and default_recipe:
        chat_template_file = default_recipe.chat_template_file

    spec = ovr.get("spec", recipe.spec)

    # --- kv_cache with size-based fallback ---
    kv_cache = ovr.get("kv_cache", recipe.kv_cache)
    if kv_cache is None and default_recipe:
        kv_cache = default_recipe.kv_cache
    if kv_cache is None and files.weight_bytes > options.kv_quant_over:
        kv_cache = "q8_0"

    # --- mmproj_offload with size-based fallback ---
    mmproj_offload = ovr.get("mmproj_offload", recipe.mmproj_offload)
    if mmproj_offload is None and default_recipe:
        mmproj_offload = default_recipe.mmproj_offload
    if mmproj_offload is None and files.weight_bytes > options.mmproj_offload_over:
        mmproj_offload = True

    # --- sampling / chat_template_kwargs (no default fallback) ---
    sampling = ovr.get("sampling", recipe.sampling) or {}
    chat_template_kwargs = ovr.get("chat_template_kwargs", recipe.chat_template_kwargs)

    extra_flags: list[str] = ovr.get("extra_flags", list(recipe.extra_flags))
    if not extra_flags and default_recipe:
        extra_flags = list(default_recipe.extra_flags)

    provenance: dict[str, FieldSource] = {
        "binary": binary_source,
        "kv_cache": _source_simple(ovr, recipe, default_recipe, "kv_cache"),
        "mmproj_offload": _source_simple(ovr, recipe, default_recipe, "mmproj_offload"),
        "spec": _source_simple(ovr, recipe, default_recipe, "spec"),
        "ctx_min": _source_simple(ovr, recipe, default_recipe, "ctx_min"),
        "ctx_size": _source_simple(ovr, recipe, default_recipe, "ctx_size"),
        "parallel": _source_simple(ovr, recipe, default_recipe, "parallel"),
        "reasoning_budget": _source_simple(ovr, recipe, default_recipe, "reasoning_budget"),
        "reasoning_budget_message": _source_simple(
            ovr, recipe, default_recipe, "reasoning_budget_message"
        ),
        "reasoning_effort": _source_simple(ovr, recipe, default_recipe, "reasoning_effort"),
        "chat_template_file": _source_simple(ovr, recipe, default_recipe, "chat_template_file"),
        "sampling": _source_recipe_only(ovr, recipe, "sampling"),
        "chat_template_kwargs": _source_recipe_only(ovr, recipe, "chat_template_kwargs"),
        "extra_flags": _source_recipe_only(ovr, recipe, "extra_flags"),
        # ``device`` reads from the ``device`` key (canonical) or the
        # legacy ``gpu`` key (alias) — both count as OVERRIDE for
        # provenance.
        "device": (
            FieldSource.OVERRIDE
            if "device" in ovr or "gpu" in ovr
            else _source_simple(ovr, recipe, default_recipe, "device")
        ),
    }

    # --- the engine renders the command ---
    hardcoded_flags = (
        tuple(options.hardcoded_flags)
        if options.hardcoded_flags is not None
        else DEFAULT_HARDCODED_FLAGS
    )
    knobs: dict[str, Any] = {
        "binary": resolved_binary,
        "kv_cache": kv_cache,
        "mmproj_offload": mmproj_offload,
        "spec": spec,
        "ctx_min": ctx_min,
        "ctx_size": ctx_size,
        "parallel": parallel,
        "reasoning_budget": reasoning_budget,
        "reasoning_budget_message": reasoning_budget_message,
        "chat_template_file": (
            _resolve_chat_template_file(chat_template_file) if chat_template_file else None
        ),
        "sampling": sampling,
        "chat_template_kwargs": chat_template_kwargs,
        "extra_flags": tuple(extra_flags),
    }
    # The service-level knob slice fills the gaps the override and the
    # recipe left.
    for knob_name, knob_value in options.engine_knobs.get("llama-server", {}).items():
        if knobs.get(knob_name) is None:
            knobs[knob_name] = knob_value

    module = _engine_module_for(recipe, files.model_kind)
    command = module.render(
        EngineRenderRequest(
            option=option or _legacy_option(module.engine_type, files.model_kind, resolved_binary),
            identity=identity or EngineIdentity(deployment=Deployment.BINARY, ref=resolved_binary),
            knobs=knobs,
            files=files,
            device=device,
            model_kind=files.model_kind,
            extra={"provenance": provenance, "hardcoded_flags": hardcoded_flags},
        )
    )

    return EvaluatedConfig(
        name=name,
        entry_id=entry_id,
        matched_recipe=recipe.name,
        binary=resolved_binary,
        files=files,
        kv_cache=kv_cache,
        mmproj_offload=mmproj_offload,
        spec=spec,
        ctx_min=ctx_min,
        ctx_size=ctx_size,
        parallel=parallel,
        reasoning_budget=reasoning_budget,
        reasoning_budget_message=reasoning_budget_message,
        reasoning_effort=reasoning_effort,
        chat_template_file=chat_template_file,
        sampling=sampling,
        chat_template_kwargs=chat_template_kwargs,
        provenance=provenance,
        cmd=command.cmd,
        device=device,
        env=command.env,
        hardcoded_flags=hardcoded_flags,
        engine_selection=selection,
        command=command,
    )


def _select_engine(
    model_kind: ModelKind,
    recipe: Recipe,
    overrides: dict[str, Any],
    options: BuildOptions,
    device: ComputeDevice | None,
) -> EngineSelection:
    """The engine option that serves this model.

    No engine option serves the model kind → the legacy binary path
    (the operator's own build). Every other outcome is the cascade's
    answer, error included.
    """
    kind = model_kind.value
    candidates = [option for option in options.engine_options if kind in option.model_kinds]
    if not candidates:
        # No engine option serves this model kind: the legacy binary path.
        return EngineSelection(None, "default")
    return select_engine_option(
        model_kind=kind,
        options=options.engine_options,
        device=device,
        override_key=overrides.get(ENGINE_OVERRIDE_KEY),
        recipe_type=recipe_engine_type(recipe),
        service_keys=options.service_engine_keys,
    )


def _engine_module_for(recipe: Recipe, model_kind: ModelKind) -> EngineModule:
    """The module that renders this model."""
    engine_type = recipe_engine_type(recipe)
    if engine_type is not None:
        return engine_module(engine_type)
    module = engine_module_for_kind(model_kind.value)
    if module is None:
        raise EngineSelectionError(f"no engine module serves {model_kind} models")
    return module


def _legacy_option(
    engine_type: str,
    model_kind: ModelKind,
    binary: str,
) -> EngineOption:
    """The engine option for the legacy path: the operator's own binary."""
    return EngineOption(
        name="legacy",
        engine_type=engine_type,
        key=None,
        backend=None,
        model_kinds=(model_kind.value,),
        identity=EngineIdentity(deployment=Deployment.BINARY, ref=binary),
        order=-1,
    )


def _container_option(
    engine_type: str,
    model_kind: ModelKind,
    image_ref: str,
) -> EngineOption:
    """The engine option for a container that pulls its image on first start."""
    return EngineOption(
        name=engine_type,
        engine_type=engine_type,
        key=None,
        backend=None,
        model_kinds=(model_kind.value,),
        identity=EngineIdentity(deployment=Deployment.CONTAINER, ref=image_ref),
        order=-1,
    )


def _radiance_cascade_value(
    overrides: RadianceRecipe,
    recipe: Recipe,
    key: str,
    fallback: Any,
) -> tuple[Any, FieldSource]:
    if key in overrides.model_fields_set:
        value = getattr(overrides, key)
        if value is not None:
            return value, FieldSource.OVERRIDE
    radiance_recipe = recipe.radiance
    if radiance_recipe is not None and key in radiance_recipe.model_fields_set:
        value = getattr(radiance_recipe, key)
        if value is not None:
            return value, FieldSource.RECIPE
    return fallback, FieldSource.COMPUTED


def _evaluate_radiance_recipe(
    recipe: Recipe,
    files: DetectedFileSet,
    *,
    entry_id: str,
    name: str,
    options: BuildOptions,
    overrides: dict[str, Any],
) -> EvaluatedConfig:
    base_settings = options.radiance
    if base_settings is None:
        raise RuntimeError("radiance engine is not available")
    if files.main is None:
        raise ValueError(f"radiance model {entry_id!r} has no main file")

    raw_override = overrides.get("radiance")
    radiance_overrides = RadianceRecipe.model_validate(raw_override or {})
    tp, tp_source = _radiance_cascade_value(radiance_overrides, recipe, "tp", base_settings.tp)
    max_model_len, max_model_len_source = _radiance_cascade_value(
        radiance_overrides, recipe, "max_model_len", base_settings.max_model_len
    )
    max_num_seqs, max_num_seqs_source = _radiance_cascade_value(
        radiance_overrides, recipe, "max_num_seqs", base_settings.max_num_seqs
    )
    kv_cache_dtype, kv_cache_dtype_source = _radiance_cascade_value(
        radiance_overrides, recipe, "kv_cache_dtype", base_settings.kv_cache_dtype
    )
    gpu_headroom_mib, gpu_headroom_mib_source = _radiance_cascade_value(
        radiance_overrides, recipe, "gpu_headroom_mib", base_settings.gpu_headroom_mib
    )
    extra_config, extra_config_source = _radiance_cascade_value(
        radiance_overrides, recipe, "extra_config", base_settings.extra_config
    )
    settings = replace(
        base_settings,
        tp=int(tp),
        max_model_len=int(max_model_len),
        max_num_seqs=int(max_num_seqs),
        kv_cache_dtype=KvCacheDtype(kv_cache_dtype),
        gpu_headroom_mib=int(gpu_headroom_mib),
        extra_config=dict(extra_config),
    )

    # --- the engine option that serves this model ---
    # Radiance models carry no device pin: the container selects its own
    # GPU (ROCR_VISIBLE_DEVICES). The cascade therefore gets no device
    # for them, and the host's accelerator does not gate the choice.
    selection = _select_engine(files.model_kind, recipe, overrides, options, None)
    option = selection.option
    if selection.error and option is None:
        raise EngineSelectionError(selection.error)

    # The core ``reasoning_effort`` field (a Recipe field, not a radiance
    # one): top-level override key first, then the recipe. Radiance has no
    # default-recipe layer, so unset stays None: the exporter default.
    reasoning_effort = overrides.get("reasoning_effort", recipe.reasoning_effort)
    provenance = {
        "tp": tp_source,
        "max_model_len": max_model_len_source,
        "max_num_seqs": max_num_seqs_source,
        "kv_cache_dtype": kv_cache_dtype_source,
        "gpu_headroom_mib": gpu_headroom_mib_source,
        "extra_config": extra_config_source,
        "ctx_size": max_model_len_source,
        "reasoning_effort": (
            FieldSource.OVERRIDE
            if "reasoning_effort" in overrides
            else _source_simple(overrides, recipe, None, "reasoning_effort")
        ),
    }
    module = _engine_module_for(recipe, files.model_kind)
    command = module.render(
        EngineRenderRequest(
            option=option
            or _container_option(module.engine_type, files.model_kind, settings.image_ref),
            identity=(
                option.identity
                if option is not None and option.identity is not None
                else EngineIdentity(deployment=Deployment.CONTAINER, ref=settings.image_ref)
            ),
            knobs={
                "tp": settings.tp,
                "max_model_len": settings.max_model_len,
                "max_num_seqs": settings.max_num_seqs,
                "kv_cache_dtype": settings.kv_cache_dtype,
                "gpu_headroom_mib": settings.gpu_headroom_mib,
                "extra_config": dict(settings.extra_config),
            },
            files=files,
            device=None,
            model_kind=files.model_kind,
            extra={"settings": settings, "entry_id": entry_id},
        )
    )
    config_path = command.sidecars[0].path if command.sidecars else None
    config_text = command.sidecars[0].content if command.sidecars else None
    return EvaluatedConfig(
        name=name,
        entry_id=entry_id,
        matched_recipe=recipe.name,
        binary="",
        files=files,
        kv_cache=None,
        mmproj_offload=None,
        spec=None,
        ctx_min=None,
        ctx_size=settings.max_model_len,
        parallel=None,
        reasoning_budget=None,
        reasoning_budget_message=None,
        reasoning_effort=reasoning_effort,
        chat_template_file=None,
        sampling={},
        chat_template_kwargs={},
        provenance=provenance,
        cmd=command.cmd,
        extra_flags=(),
        device=None,
        env=command.env,
        hardcoded_flags=(),
        model_kind=ModelKind.RAD,
        radiance=settings,
        radiance_config_path=config_path,
        radiance_config=config_text,
        engine_selection=selection,
        command=command,
    )


def _model_validation_error(
    exc: ValidationError,
    *,
    entry_id: str,
    name: str,
) -> ModelEvaluationError:
    details = exc.errors()
    if not details:
        return ModelEvaluationError(entry_id=entry_id, name=name, message=str(exc))
    first = details[0]
    location = ".".join(str(part) for part in first.get("loc", ()))
    message = str(first.get("msg", "invalid value"))
    if location:
        message = f"{location}: {message}"
    return ModelEvaluationError(entry_id=entry_id, name=name, message=message)


def evaluate_all_report(
    catalog: Catalog,
    recipes: Recipes,
    overrides: dict[str, dict[str, Any]] | None = None,
    *,
    binary_override: str | None = None,
    options: BuildOptions,
) -> EvaluationReport:
    """Evaluate every catalog entry, isolating invalid per-model overrides."""
    configs: dict[str, EvaluatedConfig] = {}
    errors: list[ModelEvaluationError] = []
    for match in walk_models(
        catalog,
        recipes,
        overrides=overrides,
        binary_override=binary_override,
        options=options,
    ):
        display = make_display_name(match.files.filename, match.recipe, match.multi_match)
        try:
            evaluated = evaluate_recipe(
                match.recipe,
                match.files,
                entry_id=match.entry_id,
                name=display,
                default_recipe=recipes.default,
                binary_override=binary_override,
                options=options,
                overrides=match.entry_overrides,
            )
        except ValidationError as exc:
            errors.append(_model_validation_error(exc, entry_id=match.entry_id, name=display))
            continue
        except EngineSelectionError as exc:
            errors.append(
                ModelEvaluationError(entry_id=match.entry_id, name=display, message=str(exc))
            )
            continue
        configs[match.entry_id] = evaluated
    return EvaluationReport(configs=configs, errors=tuple(errors))


def evaluate_all(
    catalog: Catalog,
    recipes: Recipes,
    overrides: dict[str, dict[str, Any]] | None = None,
    *,
    binary_override: str | None = None,
    options: BuildOptions,
) -> dict[str, EvaluatedConfig]:
    """Evaluate every LLM catalog entry. Returns ``{entry_id: EvaluatedConfig}``.

    Uses the same filter as :func:`build_config`, so the UI sees only
    models that actually make it into config.yaml.
    """
    return evaluate_all_report(
        catalog,
        recipes,
        overrides=overrides,
        binary_override=binary_override,
        options=options,
    ).configs


# ===========================================================================
# build_entry / build_config — YAML write path
# ===========================================================================


def build_entry(
    entry: ModelEntry,
    recipe: Recipe,
    file_set: DetectedFileSet,
    *,
    entry_id: str,
    multi_match: bool,
    default_recipe: Recipe | None = None,
    binary_override: str | None = None,
    options: BuildOptions,
    overrides: dict[str, Any] | None = None,
) -> tuple[str, dict]:
    """Build one config.yaml entry by evaluating the recipe.

    Returns ``(entry_id, data)`` where ``data`` is the dict that
    :func:`emit_payload` serializes.
    """
    piece_name = file_set.filename
    display = make_display_name(piece_name, recipe, multi_match)
    evaluated = evaluate_recipe(
        recipe,
        file_set,
        entry_id=entry_id,
        name=display,
        default_recipe=default_recipe,
        binary_override=binary_override,
        options=options,
        overrides=overrides,
    )
    command = evaluated.command
    if command is None:
        raise RuntimeError(f"model {entry_id!r} was not rendered by an engine")

    payload: dict[str, Any] = {
        "name": evaluated.name,
        "cmd": command.cmd + "\n",
    }
    if command.cmd_stop:
        payload["cmdStop"] = command.cmd_stop
    if command.check_endpoint:
        payload["checkEndpoint"] = command.check_endpoint
    if command.proxy:
        payload["proxy"] = command.proxy
    payload["ttl"] = command.ttl
    if command.unload_timeout_s is not None:
        payload["unloadTimeout"] = command.unload_timeout_s
    payload["resolved_from"] = evaluated.matched_recipe
    # Only emit ``env`` when there is something to inject. Empty list
    # clutters the rendered YAML and is the default for the no-device
    # case (every host without GPUs, every cpu binary).
    if command.env:
        payload["env"] = list(command.env)
    sidecars: list[dict[str, Any]] = []
    for sidecar in command.sidecars:
        # The knobs ride in the mounted file, so config.yaml would not change
        # when they do. The hash of the file makes it change, which makes
        # llama-swap reload and restart the container with the new file.
        if sidecar.hash_key:
            payload[sidecar.hash_key] = _config_hash(sidecar.content)
        sidecars.append(
            {
                "path": str(sidecar.path),
                "content": sidecar.content,
                "hash_key": sidecar.hash_key,
            }
        )
    if sidecars:
        payload[SIDECAR_KEY] = sidecars
    return entry_id, payload


def build_config(
    catalog: Catalog,
    recipes: Recipes,
    overrides: dict[str, dict[str, Any]] | None = None,
    *,
    binary_override: str | None = None,
    options: BuildOptions,
) -> list[tuple[str, dict]]:
    """Walk the catalog, match recipes, apply overrides, emit entries.

    Uses :func:`walk_models` as the filter (single source of truth for
    "which entries make it into config.yaml").
    """
    entries: list[tuple[str, dict]] = []
    for match in walk_models(
        catalog,
        recipes,
        overrides=overrides,
        binary_override=binary_override,
        options=options,
    ):
        try:
            _, data = build_entry(
                match.entry,
                match.recipe,
                match.files,
                entry_id=match.entry_id,
                multi_match=match.multi_match,
                default_recipe=recipes.default,
                binary_override=binary_override,
                options=options,
                overrides=match.entry_overrides,
            )
        except (ValidationError, EngineSelectionError):
            continue
        entries.append((match.entry_id, data))
    return entries


# ===========================================================================
# YAML emission
# ===========================================================================


def emit_payload(
    entries: list[tuple[str, dict]],
    root: str,
    generated_at: str,
    *,
    health_check_timeout_s: int = 60,
) -> dict:
    """Build the dict that ``yaml.safe_dump`` will serialize.

    ``cmd`` values are wrapped in :class:`_LiteralBlock` so PyYAML
    emits them as ``|`` literal block scalars (matching the format
    produced by ``bin/build-config.py``'s hand-rolled emitter). The
    structure matches what llama-swap's config loader expects.

    ``generated_at`` and ``root`` are embedded so the Streamlit config
    editor can show "stale" when the catalog has changed since
    ``config.yaml`` was last written (:func:`read_generated_at`). The
    fields are extra metadata not consumed by llama-swap; harmless to
    leave in place.
    """
    models = {}
    for entry_id, data in entries:
        d = dict(data)
        d.pop(SIDECAR_KEY, None)
        if "cmd" in d:
            d["cmd"] = _LiteralBlock(d["cmd"])
        models[entry_id] = d
    return {
        "healthCheckTimeout": health_check_timeout_s,
        "logLevel": "info",
        "generated_at": generated_at,
        "root": root,
        "models": models,
    }


def _config_hash(text: str | None) -> str:
    """A short digest of a sidecar file's content."""
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class _LiteralBlock(str):
    """Marker subclass that triggers PyYAML's literal-block representer."""


def _literal_block_representer(dumper, data):
    # PyYAML's represent_scalar signature is duck-typed; we declare the
    # param loosely so pyright doesn't complain about SafeDumper vs Dumper.
    return dumper.represent_scalar("tag:yaml.org,2002:str", str(data), style="|")


yaml.add_representer(_LiteralBlock, _literal_block_representer, Dumper=yaml.SafeDumper)


def write_config(
    path: Path,
    entries: list[tuple[str, dict]],
    *,
    root: str,
    generated_at: str,
    health_check_timeout_s: int = 60,
) -> bool:
    """Write ``config.yaml`` and the files it mounts. True iff anything changed.

    Preserves the existing mtime on no-op rebuilds so llama-swap's
    ``-watch-config`` doesn't reload on a no-op (this is the same
    safety the old hand-rolled emitter had).

    A radiance entry mounts a file of its own. It is written first: a
    reload can start a container at any moment, and the container needs the
    file it mounts to be there.
    """
    changed = _write_sidecars(entries)
    payload = emit_payload(
        entries,
        root,
        generated_at,
        health_check_timeout_s=health_check_timeout_s,
    )
    text = yaml.safe_dump(
        payload,
        sort_keys=False,
        default_flow_style=False,
        width=10000,
    )
    try:
        existing = path.read_text()
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return True
    if existing == text:
        return changed
    path.write_text(text)
    return True


def _write_sidecars(entries: list[tuple[str, dict]]) -> bool:
    """Write the files the entries mount. True iff anything changed."""
    changed = False
    for _entry_id, data in entries:
        for sidecar in data.get(SIDECAR_KEY) or []:
            path = Path(str(sidecar["path"]))
            content = str(sidecar["content"])
            try:
                if path.read_text() == content:
                    continue
            except (FileNotFoundError, OSError):
                pass
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            changed = True
    return changed


def read_generated_at(path: Path) -> str | None:
    """Read the ``generated_at`` timestamp embedded by :func:`emit_payload`.

    Two forms are recognized:

    1. The new form written by :func:`emit_payload`:
       ``generated_at: 'YYYY-MM-DDTHH:MM:SS+TZ'`` (YAML field).
    2. The legacy form written by ``bin/build-config.py`` (still in use
       via ``make all`` until Phase 10 retirement):
       ``# llama-swap config generated YYYY-MM-DDTHH:MM:SS+TZ`` (header
       comment).

    Returns None if the file is missing, malformed, or contains no
    timestamp in either form. The catalog-editor "stale" indicator
    treats None as stale-by-default.
    """
    try:
        text = path.read_text()
    except (FileNotFoundError, OSError):
        return None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError:
        raw = None
    if isinstance(raw, dict):
        value = raw.get("generated_at")
        if isinstance(value, str):
            return value
    comment_match = re.search(
        r"^#\s*llama-swap config generated (\S+)\s*$",
        text,
        re.MULTILINE,
    )
    if comment_match is not None:
        return comment_match.group(1)
    return None


def is_config_stale(config_path: Path, *, catalog_generated_at: str) -> bool:
    """True iff ``config.yaml`` is older than the current catalog."""
    embedded = read_generated_at(config_path)
    if embedded is None:
        return True
    return embedded != catalog_generated_at


__all__ = [
    "DEFAULT_BINARY_REL",
    "DEFAULT_HARDCODED_FLAGS",
    "DEFAULT_KV_QUANT_OVER",
    "DEFAULT_MMPROJ_OFFLOAD_OVER",
    "BuildOptions",
    "DetectedFileSet",
    "EngineCommand",
    "EngineSelection",
    "EvaluatedConfig",
    "EvaluationReport",
    "FieldSource",
    "ModelEvaluationError",
    "ModelMatch",
    "build_config",
    "build_entry",
    "detect_file_sets",
    "evaluate_all",
    "evaluate_all_report",
    "evaluate_recipe",
    "is_config_stale",
    "make_display_name",
    "make_entry_id",
    "read_generated_at",
    "short_source_label",
    "walk_models",
    "write_config",
]
