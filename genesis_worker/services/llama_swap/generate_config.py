"""config.yaml generation: catalog + recipes + overrides → structured config + cmd.

This module owns the whole pipeline:

  1. :func:`walk_models` — filter LLM candidates, walk catalog, yield :class:`ModelMatch`
  2. :func:`evaluate_recipe` — resolve the knobs (override > recipe > default
     recipe > service > computed), pick the engine option, delegate the
     rendering to the engine that owns it
  3. :func:`build_entry` — assemble the llama-swap payload from the engine's command

Both the YAML writer (:func:`build_config`) and the config editor UI
(:func:`evaluate_all`) consume from this single pipeline.

The core names no knob: it asks the engine's spec which knobs exist and
what they accept, and it hands the resolved values to the engine.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import warnings
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from ...contracts import Catalog, ComputeDevice, Hardware, ModelEntry, ModelPiece
from ...utils.shards import ShardCandidate, group_shards
from .engines import engine_module, engine_module_for_kind
from .engines.base import (
    AgentModelInfo,
    DetectedFileSet,
    EngineCommand,
    EngineModule,
    EngineOption,
    EngineRenderRequest,
    ModelKind,
    model_kind_for_file,
)
from .engines.knobs import (
    EngineKnobSpec,
    FieldSource,
    KnobLayers,
    KnobValidationError,
    resolve_knobs,
    resolve_paths,
    select_knobs,
    validate_knobs,
)
from .engines.llama_server import (
    DEFAULT_HARDCODED_FLAGS,
    DEFAULT_KV_QUANT_OVER,
    DEFAULT_MMPROJ_OFFLOAD_OVER,
)
from .engines.selection import EngineSelection, EngineSelectionError, select_engine_option
from .recipes import (
    Recipe,
    Recipes,
    recipe_engine_type,
)

# The payload key the sidecar files travel under. They are stripped
# before the payload is serialized: the files are written beside
# config.yaml and mounted by the engine, not named in it.
SIDECAR_KEY = "_sidecars"

# The payload key the model links travel under. They are stripped
# before the payload is serialized: the links are written beside
# config.yaml and read by the engine's command, not named in it.
LINKS_KEY = "_links"

# The per-model override key that names the engine option for a model.
ENGINE_OVERRIDE_KEY = "engine"

# The override keys the core owns: they are not engine knobs.
CORE_OVERRIDE_KEYS = frozenset(
    {
        "device",
        "gpu",  # the legacy alias of ``device``
        "reasoning_effort",
        ENGINE_OVERRIDE_KEY,
        "radiance",  # the pre-registry nested block
    }
)

# The legacy path: the operator runs their own llama-server build.
DEFAULT_BINARY_REL = "vendor/llama.cpp/build/bin/llama-server"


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
    ``engine_extra`` is the per-engine-type context the service supplies
    (the radiance deployment: the render groups, the config directory).

    ``model_dir`` is the directory the generator materialises the model
    links in: a split family is loaded from a directory of links beside
    the config, because llama.cpp finds a split model's siblings by
    name, beside the file it is given.

    ``hardware`` is the host's GPU snapshot. An engine that runs in a
    container needs it to ask the daemon for the right GPU access
    (the NVIDIA OCI runtime, the CDI specs, the Vulkan render node).
    """

    repo_root: Path
    kv_quant_over: int = DEFAULT_KV_QUANT_OVER
    mmproj_offload_over: int = DEFAULT_MMPROJ_OFFLOAD_OVER
    default_binary_rel: str = DEFAULT_BINARY_REL
    engine_options: tuple[EngineOption, ...] = ()
    device: ComputeDevice | None = None
    hardware: Hardware | None = None
    service_engine_keys: Mapping[str, str] = field(default_factory=dict)
    engine_knobs: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    engine_extra: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    model_dir: Path | None = None
    # Always-injected cmd flags. ``None`` → :data:`DEFAULT_HARDCODED_FLAGS`;
    # a non-empty tuple replaces the default set wholesale. Supplied from
    # the service's ``hardcoded_flags`` option (status-page editable).
    hardcoded_flags: tuple[str, ...] | None = None
    health_check_timeout_s: int = 60


@dataclass(frozen=True)
class EvaluatedConfig:
    """Effective config for one model: every resolved knob, with provenance."""

    name: str
    entry_id: str
    matched_recipe: str | None
    files: DetectedFileSet
    # The resolved knob values, and where each of them came from.
    knobs: Mapping[str, Any]
    provenance: Mapping[str, FieldSource]
    cmd: str
    # What the pi exporter needs to know about the model, as the engine
    # answers it.
    agent: AgentModelInfo
    # The engine type that rendered this model.
    engine_type: str = ""
    # Accepted reasoning_effort values for this entry (recipe/override).
    # Engine-agnostic core metadata consumed by the pi export only;
    # ``None`` means no recorded vocabulary, the exporter applies its
    # default. Never serialised into llama-swap's config.yaml.
    reasoning_effort: list[str] | None = None
    device: ComputeDevice | None = None
    # Env-var entries to set on the child process. Rendered by the
    # engine (it owns the device env handling). Emitted to
    # ``models.*.env`` in the YAML payload; llama-swap injects them
    # before exec'ing ``cmd`` (ADR-039 §4).
    env: tuple[str, ...] = ()
    hardcoded_flags: tuple[str, ...] = DEFAULT_HARDCODED_FLAGS
    model_kind: ModelKind = ModelKind.GGUF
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
class SkippedFamily:
    """A family that could not be served, and why."""

    stem: str
    message: str


@dataclass(frozen=True)
class FamilyDetection:
    """The families an entry's weight files group into."""

    file_sets: tuple[DetectedFileSet, ...]
    skipped: tuple[SkippedFamily, ...] = ()
    warnings: tuple[str, ...] = ()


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


def detect_families(entry: ModelEntry) -> FamilyDetection:
    """Group the entry's weight files into the families the engine serves.

    A split GGUF is one model with N files: the family is the unit the
    engine loads, not the file. An incomplete family (a shard missing
    from the vault) is skipped with a named error rather than served
    broken.

    The projector and the draft belong to a family, not to a shard: a
    projector in the family's own directory serves it, otherwise the
    repo-root projector serves every family; a draft serves the family
    whose quantisation it names.
    """
    mains = [p for p in entry.pieces if p.role == "main"]
    mmprojs = [p for p in entry.pieces if p.role == "mmproj"]
    drafts = [p for p in entry.pieces if p.role == "mtp"]
    grouping = group_shards(
        ShardCandidate(path=piece.path, name=piece.filename, bytes=piece.bytes) for piece in mains
    )
    catalog_names = {piece.path: piece.filename for piece in mains}
    drafts_by_family = _drafts_by_family([family.stem for family in grouping.families], drafts)
    file_sets: list[DetectedFileSet] = []
    skipped: list[SkippedFamily] = []
    for family in grouping.families:
        if family.error is not None:
            skipped.append(SkippedFamily(stem=family.stem, message=family.error))
            continue
        first = family.shards[0]
        filename = catalog_names.get(first.path, first.name)
        projector = _projector_for(mmprojs, _directory_of(filename))
        draft = drafts_by_family.get(family.stem)
        file_sets.append(
            DetectedFileSet(
                main=first.path,
                filename=filename,
                mmproj=projector.path if projector else None,
                draft=draft.path if draft else None,
                is_mtp=(
                    draft is not None
                    or "mtp" in entry.name.lower()
                    or any("mtp" in shard.name.lower() for shard in family.shards)
                ),
                weight_bytes=family.bytes,
                model_kind=model_kind_for_file(Path(first.name)),
                family=family.stem,
                shards=family.shards,
                mmproj_name=Path(projector.filename).name if projector else "",
                draft_name=Path(draft.filename).name if draft else "",
            )
        )
    return FamilyDetection(
        file_sets=tuple(file_sets),
        skipped=tuple(skipped),
        warnings=grouping.warnings,
    )


def _directory_of(filename: str) -> str:
    """The directory part of a catalog filename."""
    head, separator, _tail = filename.rpartition("/")
    return head if separator else ""


def _projector_for(mmprojs: list[ModelPiece], family_dir: str) -> ModelPiece | None:
    """The projector that serves a family.

    A projector in the family's own directory belongs to it; otherwise
    the repo-root projector serves every family. Several projectors at
    the root: the first by name.
    """
    in_family = [piece for piece in mmprojs if _directory_of(piece.filename) == family_dir]
    if in_family:
        return min(in_family, key=lambda piece: piece.filename)
    at_root = [piece for piece in mmprojs if _directory_of(piece.filename) == ""]
    if at_root:
        return min(at_root, key=lambda piece: piece.filename)
    return None


def _draft_stem(filename: str) -> str:
    """The draft's stem: the name without its mtp marker."""
    stem = Path(filename).stem
    if stem.lower().startswith("mtp-"):
        stem = stem[len("mtp-") :]
    if stem.lower().endswith("-mtp"):
        stem = stem[: -len("-mtp")]
    return stem


def _quant_token(stem: str) -> str:
    """The quantisation token of a name: its last dash-separated part."""
    return stem.rsplit("-", 1)[-1]


def _draft_matches(family_stem: str, draft: ModelPiece) -> bool:
    """Whether the draft belongs to the family."""
    stem = _draft_stem(draft.filename)
    if stem == family_stem:
        return True
    draft_token = _quant_token(stem)
    if draft_token and draft_token in family_stem:
        return True
    family_token = _quant_token(family_stem)
    return bool(family_token) and family_token in stem


def _drafts_by_family(
    stems: list[str],
    drafts: list[ModelPiece],
) -> dict[str, ModelPiece | None]:
    """The draft that serves each family.

    A draft serves the family whose stem it names, or whose
    quantisation it names. A repo with one family and one draft: the
    draft serves it. Anything less certain attaches no draft: the
    wrong draft is worse than none.
    """
    if not drafts:
        return {}
    fitting = {draft: [stem for stem in stems if _draft_matches(stem, draft)] for draft in drafts}
    ambiguous = {draft for draft, matched in fitting.items() if len(matched) > 1}
    chosen: dict[str, ModelPiece | None] = {}
    unmatched: list[str] = []
    for stem in stems:
        matches = [
            draft for draft in drafts if draft not in ambiguous and _draft_matches(stem, draft)
        ]
        if len(matches) == 1:
            chosen[stem] = matches[0]
            continue
        chosen[stem] = None
        if not matches:
            unmatched.append(stem)
    if unmatched and len(stems) == 1 and len(drafts) == 1:
        chosen[unmatched[0]] = drafts[0]
    return chosen


def detect_file_sets(entry: ModelEntry) -> list[DetectedFileSet]:
    """The file sets of the entry's servable families.

    One set per family: a split GGUF is one model, not one file per
    shard.
    """
    return list(detect_families(entry).file_sets)


def _strip_weight_extension(name: str) -> str:
    """The name without its weight extension, so it cannot become a YAML-key suffix."""
    for extension in (".gguf", ".rad"):
        if name.lower().endswith(extension):
            return name[: -len(extension)]
    return name


def _sanitize_id(name: str) -> str:
    """The slug an entry id is built from."""
    return re.sub(r"[^a-z0-9]+", "-", name.split("/", 1)[-1].lower()).strip("-")


def _display_stem(files: DetectedFileSet) -> str:
    """The name an entry is shown under: the family's stem.

    A split model is named after its variant, not after one of its
    shards.
    """
    return files.family or _strip_weight_extension(files.filename)


def _preferred_engine(model_kind: ModelKind, options: BuildOptions) -> str | None:
    """The engine the cascade would pick for this kind, with no recipe narrowing.

    Two recipes may name the same family on different engines; the one
    whose engine the operator's choice — or the hardware — picks serves
    the family. The device is the service-level one: the per-model pin
    is resolved later, when the model is evaluated.

    ADR-060: one entry per family.
    """
    selection = select_engine_option(
        model_kind=model_kind.value,
        options=options.engine_options,
        device=options.device,
        override_key=None,
        recipe_type=None,
        service_keys=options.service_engine_keys,
    )
    option = selection.option
    return option.engine_type if option is not None else None


def _legacy_entry_id(shard_name: str, recipe: Recipe, multi_match: bool) -> str:
    """The entry id a shard carried before the families replaced the shards.

    A sharded model used to be one entry per shard, so an override
    written against a per-shard id has to keep reaching the family.
    """
    base = _sanitize_id(_strip_weight_extension(shard_name))
    if multi_match:
        suffix = recipe.name.split(".")[-1].split("-")[-1]
        base = f"{base}-{suffix}"
    return base


def _family_overrides(
    overrides: Mapping[str, dict[str, Any]],
    files: DetectedFileSet,
    recipe: Recipe,
    multi_match: bool,
) -> dict[str, Any] | None:
    """The override that applies to the family.

    The family id first; then the legacy per-shard ids of the family.
    """
    for shard in files.shards:
        legacy = overrides.get(_legacy_entry_id(shard.name, recipe, multi_match))
        if legacy is not None:
            return legacy
    return None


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
    options: BuildOptions,
    skips: list[ModelEvaluationError] | None = None,
) -> Iterator[ModelMatch]:
    """Walk catalog with same filter as config.yaml. Yields per-model-match.

    This is the single source of truth for "which entries make it into
    config.yaml". Both :func:`build_config` (yaml writer) and
    :func:`evaluate_all` (config editor UI) iterate from this.

    ``skips`` collects the families the walk could not serve (a shard
    missing from the vault), so the caller can report them.
    """
    ovr = overrides or {}
    all_ids: set[str] = set()

    for source_key, entries_for_source in catalog.by_source().items():
        for entry in entries_for_source:
            if not _is_llm_candidate(entry, source_key):
                continue

            detection = detect_families(entry)
            if skips is not None:
                skips.extend(
                    ModelEvaluationError(
                        entry_id=_sanitize_id(skipped.stem),
                        name=skipped.stem,
                        message=skipped.message,
                    )
                    for skipped in detection.skipped
                )

            for file_set in detection.file_sets:
                resolved = recipes.resolve(
                    entry.name,
                    model_kind=file_set.model_kind,
                    preferred_engine=_preferred_engine(file_set.model_kind, options),
                )
                if not resolved.matched:
                    continue
                multi = len(resolved.matched) > 1
                for recipe in resolved.matched:
                    stem = file_set.family or _strip_weight_extension(file_set.filename)
                    entry_id = make_entry_id(
                        stem,
                        recipe,
                        multi_match=multi,
                        all_ids=all_ids,
                        source=source_key,
                    )
                    entry_overrides = ovr.get(entry_id)
                    if entry_overrides is None:
                        entry_overrides = _family_overrides(ovr, file_set, recipe, multi)
                    yield ModelMatch(
                        entry_id=entry_id,
                        entry=entry,
                        source=source_key,
                        recipe=recipe,
                        multi_match=multi,
                        files=file_set,
                        entry_overrides=entry_overrides,
                    )


# ===========================================================================
# Field resolution (provenance)
# ===========================================================================


def _resolve_device(
    ovr: dict[str, Any],
    recipe: Recipe,
    default_recipe: Recipe | None,
    options: BuildOptions,
) -> tuple[ComputeDevice | None, FieldSource]:
    """The compute device for this model, and where it came from.

    ``override > recipe > default recipe > service default``. Backward
    compat: the legacy ``gpu`` key is an alias for ``device``, so
    operators with pre-refactor overrides.yaml still see their pin
    honoured. After the yaml roundtrip, ``device`` arrives as a plain
    dict (``{"vendor": ...}`` for GpuDevice, ``{}`` for CpuDevice);
    coerce it back to a ComputeDevice here.
    """
    raw_device = ovr.get("device")
    if raw_device is None:
        raw_device = ovr.get("gpu")
    if isinstance(raw_device, dict):
        from ...contracts.host import CpuDevice, GpuDevice

        if "vendor" in raw_device:
            raw_device = GpuDevice(**raw_device)
        else:
            raw_device = CpuDevice()
    if raw_device is not None:
        return raw_device, FieldSource.OVERRIDE
    if recipe.device is not None:
        return recipe.device, FieldSource.RECIPE
    if default_recipe is not None and default_recipe.device is not None:
        return default_recipe.device, FieldSource.DEFAULT
    if options.device is not None:
        # The service default is the framework's own pick (ADR-039), not
        # a layer of the operator's.
        return options.device, FieldSource.COMPUTED
    return None, FieldSource.COMPUTED


def _resolve_reasoning_effort(
    ovr: dict[str, Any],
    recipe: Recipe,
    default_recipe: Recipe | None,
) -> tuple[list[str] | None, FieldSource]:
    """The chat template's accepted reasoning vocabulary, and its source.

    Engine-agnostic core metadata: the pi export consumes it, the
    engine never sees it.
    """
    if "reasoning_effort" in ovr:
        return ovr["reasoning_effort"], FieldSource.OVERRIDE
    if recipe.reasoning_effort is not None:
        return recipe.reasoning_effort, FieldSource.RECIPE
    if default_recipe is not None and default_recipe.reasoning_effort is not None:
        return default_recipe.reasoning_effort, FieldSource.DEFAULT
    return None, FieldSource.COMPUTED


# ===========================================================================
# The knob layers
# ===========================================================================


def _override_knobs(
    ovr: dict[str, Any],
    spec: EngineKnobSpec,
    module: EngineModule,
) -> dict[str, Any]:
    """The override's knob values.

    An unknown key is an error: it names a knob the engine does not
    have. The pre-registry nested ``radiance`` block is folded in for
    the radiance engine and ignored for the others.
    """
    unknown = sorted(
        name for name in ovr if name not in spec.names() and name not in CORE_OVERRIDE_KEYS
    )
    if unknown:
        raise KnobValidationError(
            f"the override names the unknown knob{'s' if len(unknown) > 1 else ''}: "
            f"{', '.join(repr(name) for name in unknown)}"
        )
    values = {name: value for name, value in ovr.items() if name in spec.names()}
    legacy = ovr.get("radiance")
    if module.engine_type == "radiance" and isinstance(legacy, Mapping):
        values.update({name: value for name, value in legacy.items() if name in spec.names()})
    validate_knobs(spec, values, source="the override")
    return values


def _recipe_knobs(recipe: Recipe | None, spec: EngineKnobSpec) -> dict[str, Any]:
    """The recipe's knob values, for the engine that serves the model.

    A recipe tagged with an engine type is validated against that
    engine's spec: a knob it does not declare is an error. An untagged
    recipe's knobs reach only the engines that declare them.
    """
    if recipe is None:
        return {}
    if recipe.engine is not None:
        validate_knobs(spec, recipe.knobs, source=f"recipe {recipe.name!r}")
        return dict(recipe.knobs)
    values = select_knobs(spec, recipe.knobs)
    validate_knobs(spec, values, source=f"recipe {recipe.name!r}")
    return values


def _knob_layers(
    recipe: Recipe,
    default_recipe: Recipe | None,
    ovr: dict[str, Any],
    module: EngineModule,
    spec: EngineKnobSpec,
    options: BuildOptions,
    *,
    drop_recipe: bool = False,
) -> KnobLayers:
    """The layers the knobs resolve through.

    ``drop_recipe`` empties the recipe's layer: the recipe names
    another engine, so its knobs belong to that engine and are not
    this model's.
    """
    service = dict(options.engine_knobs.get(module.engine_type, {}))
    validate_knobs(spec, service, source=f"the {module.engine_type} service option slice")
    return KnobLayers(
        override=_override_knobs(ovr, spec, module),
        recipe={} if drop_recipe else _recipe_knobs(recipe, spec),
        default_recipe=_recipe_knobs(default_recipe, spec),
        service=service,
        computed={},
    )


def _engine_conflict(recipe: Recipe, option: EngineOption | None) -> str | None:
    """The recipe's engine tag and the selected engine disagree.

    The per-model override is the operator's explicit choice, so it
    wins: the recipe's knobs belong to the engine that was not
    selected and are dropped. The conflict is reported, knobs and all.
    """
    if recipe.engine is None or option is None or recipe.engine == option.engine_type:
        return None
    knobs = ", ".join(sorted(recipe.knobs))
    dropped = f"its knobs ({knobs}) were dropped" if knobs else "its knobs were dropped"
    return (
        f"the recipe {recipe.name!r} targets the {recipe.engine!r} engine, but the "
        f"{option.engine_type!r} engine was selected: {dropped}, because they belong "
        f"to that engine"
    )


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
    options: BuildOptions,
    overrides: dict[str, Any] | None = None,
) -> EvaluatedConfig:
    """Resolve every knob, pick the engine, render the command.

    The knob cascade is ``override > recipe > default recipe > service >
    computed``; the computed layer is the engine's own. The engine
    renders the command and answers what the pi exporter needs.

    The engine module follows the selected option: the engine that runs
    the model is the engine that renders it.
    """
    ovr = dict(overrides or {})

    # --- the device: the hardware cascade (core-level, ADR-039) ---
    device, device_source = _resolve_device(ovr, recipe, default_recipe, options)
    reasoning_effort, effort_source = _resolve_reasoning_effort(ovr, recipe, default_recipe)

    # --- the engine option that serves this model ---
    selection = _select_engine(files.model_kind, recipe, ovr, options, device)

    # --- the module that renders this model: the selected option's engine ---
    module = _module_for(selection, recipe, files.model_kind)

    # An engine that does not take the device pin must not see it: the
    # cascade's affinity check would drop the model.
    if module is not None and not module.accepts_device_pin and device is not None:
        device, device_source = None, FieldSource.COMPUTED
        selection = _select_engine(files.model_kind, recipe, ovr, options, None)
        module = _module_for(selection, recipe, files.model_kind)

    if selection.error:
        raise EngineSelectionError(selection.error)
    if module is None:
        raise EngineSelectionError(f"no engine module serves {files.model_kind} models")
    option = selection.option
    identity = option.identity if option is not None else None

    # --- the recipe's engine tag against the engine that was selected ---
    # The per-model override wins across engines, so the recipe's
    # engine-specific knobs are dropped when the two disagree.
    conflict = _engine_conflict(recipe, option)
    if conflict is not None:
        selection = replace(selection, warnings=(*selection.warnings, conflict))

    # --- the knobs ---
    spec = module.knob_spec()

    layers = _knob_layers(
        recipe,
        default_recipe,
        ovr,
        module,
        spec,
        options,
        drop_recipe=conflict is not None,
    )
    hardcoded_flags = (
        tuple(options.hardcoded_flags)
        if options.hardcoded_flags is not None
        else DEFAULT_HARDCODED_FLAGS
    )
    extra: dict[str, Any] = {
        "entry_id": entry_id,
        "legacy_binary_rel": options.default_binary_rel,
        "provenance": {},
        "hardcoded_flags": hardcoded_flags,
        "kv_quant_over": options.kv_quant_over,
        "mmproj_offload_over": options.mmproj_offload_over,
        "reasoning_effort": reasoning_effort,
        "deployment": dict(options.engine_extra.get(module.engine_type, {})),
        "hardware": options.hardware,
        "model_dir": str(options.model_dir) if options.model_dir else None,
    }
    request = EngineRenderRequest(
        option=option or _legacy_option(module.engine_type, files.model_kind),
        identity=identity,
        knobs={},
        files=files,
        device=device,
        model_kind=files.model_kind,
        extra=extra,
    )
    resolved = resolve_knobs(spec, replace(layers, computed=module.computed_knobs(request)))
    values = resolve_paths(resolved.values, spec, options.repo_root)

    render_request = replace(
        request,
        knobs=values,
        extra={**extra, "provenance": dict(resolved.provenance)},
    )
    command = module.render(render_request)
    agent = module.agent_export(render_request)

    return EvaluatedConfig(
        name=name,
        entry_id=entry_id,
        matched_recipe=recipe.name,
        files=files,
        knobs=values,
        provenance={
            **resolved.provenance,
            "device": device_source,
            "reasoning_effort": effort_source,
        },
        cmd=command.cmd,
        agent=agent,
        engine_type=module.engine_type,
        reasoning_effort=reasoning_effort,
        device=device,
        env=command.env,
        hardcoded_flags=hardcoded_flags,
        model_kind=files.model_kind,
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
        override = overrides.get(ENGINE_OVERRIDE_KEY)
        if not override:
            return EngineSelection(None, "default")
        return EngineSelection(
            None,
            "default",
            warnings=(
                (
                    f"the engine override {override!r} was ignored: no engine option "
                    f"serves {kind} models"
                ),
            ),
        )
    return select_engine_option(
        model_kind=kind,
        options=options.engine_options,
        device=device,
        override_key=overrides.get(ENGINE_OVERRIDE_KEY),
        recipe_type=recipe_engine_type(recipe),
        recipe_name=recipe.name,
        service_keys=options.service_engine_keys,
    )


def _module_for(
    selection: EngineSelection,
    recipe: Recipe,
    model_kind: ModelKind,
) -> EngineModule | None:
    """The module that renders this model: the selected option's engine.

    The selected option is the source of truth: the engine that runs the
    model is the engine that renders it. The legacy path (no engine
    option serves the model) falls back to the recipe's engine tag,
    else to the kind's only engine.
    """
    option = selection.option
    if option is not None:
        return engine_module(option.engine_type)
    engine_type = recipe_engine_type(recipe)
    if engine_type is not None:
        return engine_module(engine_type)
    return engine_module_for_kind(model_kind.value)


def _legacy_option(
    engine_type: str,
    model_kind: ModelKind,
) -> EngineOption:
    """The engine option for the legacy path: the operator's own binary."""
    return EngineOption(
        name="legacy",
        engine_type=engine_type,
        key=None,
        backend=None,
        model_kinds=(model_kind.value,),
        order=-1,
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
    options: BuildOptions,
) -> EvaluationReport:
    """Evaluate every catalog entry, isolating invalid per-model overrides."""
    configs: dict[str, EvaluatedConfig] = {}
    errors: list[ModelEvaluationError] = []
    skipped: list[ModelEvaluationError] = []
    for match in walk_models(
        catalog,
        recipes,
        overrides=overrides,
        options=options,
        skips=skipped,
    ):
        display = make_display_name(_display_stem(match.files), match.recipe, match.multi_match)
        try:
            evaluated = evaluate_recipe(
                match.recipe,
                match.files,
                entry_id=match.entry_id,
                name=display,
                default_recipe=recipes.default,
                options=options,
                overrides=match.entry_overrides,
            )
        except ValidationError as exc:
            errors.append(_model_validation_error(exc, entry_id=match.entry_id, name=display))
            continue
        except (EngineSelectionError, KnobValidationError, ValueError) as exc:
            errors.append(
                ModelEvaluationError(entry_id=match.entry_id, name=display, message=str(exc))
            )
            continue
        configs[match.entry_id] = evaluated

    errors.extend(skipped)
    return EvaluationReport(configs=configs, errors=tuple(errors))


def evaluate_all(
    catalog: Catalog,
    recipes: Recipes,
    overrides: dict[str, dict[str, Any]] | None = None,
    *,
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
    options: BuildOptions,
    overrides: dict[str, Any] | None = None,
) -> tuple[str, dict]:
    """Build one config.yaml entry by evaluating the recipe.

    Returns ``(entry_id, data)`` where ``data`` is the dict that
    :func:`emit_payload` serializes.
    """
    piece_name = _display_stem(file_set)
    display = make_display_name(piece_name, recipe, multi_match)
    evaluated = evaluate_recipe(
        recipe,
        file_set,
        entry_id=entry_id,
        name=display,
        default_recipe=default_recipe,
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
    if command.links:
        payload[LINKS_KEY] = [
            {"source": str(link.source), "link": str(link.link)} for link in command.links
        ]
    return entry_id, payload


def build_config(
    catalog: Catalog,
    recipes: Recipes,
    overrides: dict[str, dict[str, Any]] | None = None,
    *,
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
                options=options,
                overrides=match.entry_overrides,
            )
        except (ValidationError, EngineSelectionError, KnobValidationError, ValueError):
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
        d.pop(LINKS_KEY, None)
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
    model_dir: Path | None = None,
) -> bool:
    """Write ``config.yaml`` and the files it mounts. True iff anything changed.

    Preserves the existing mtime on no-op rebuilds so llama-swap's
    ``-watch-config`` doesn't reload on a no-op (this is the same
    safety the old hand-rolled emitter had).

    A radiance entry mounts a file of its own. It is written first: a
    reload can start a container at any moment, and the container needs the
    file it mounts to be there. The model links are written for the same
    reason: a split family is loaded from them.
    """
    changed = _write_sidecars(entries)
    if _write_links(entries):
        changed = True
    if _prune_model_dirs(model_dir, entries):
        changed = True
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


def _write_links(entries: list[tuple[str, dict]]) -> bool:
    """Write the model links the entries declare. True iff anything changed.

    A link that already points at the right file is left alone; one that
    points elsewhere is replaced.
    """
    changed = False
    for _entry_id, data in entries:
        for link in data.get(LINKS_KEY) or []:
            source = Path(str(link["source"]))
            dest = Path(str(link["link"]))
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink() and dest.readlink() == source:
                continue
            if dest.is_symlink() or dest.exists():
                dest.unlink()
            dest.symlink_to(source)
            changed = True
    return changed


def _prune_model_dirs(model_dir: Path | None, entries: list[tuple[str, dict]]) -> bool:
    """Remove the link directories of families that are no longer served.

    Only the directories this generator made are pruned: a link
    directory holds nothing but symlinks. A directory with real files
    in it is the operator's own — it is left alone, with a warning.
    """
    if model_dir is None or not model_dir.is_dir():
        return False
    keep = {
        Path(str(link["link"])).parent.name
        for _entry_id, data in entries
        for link in data.get(LINKS_KEY) or []
    }
    changed = False
    for child in sorted(model_dir.iterdir()):
        if child.name in keep or child.is_symlink() or not child.is_dir():
            continue
        if not _is_link_dir(child):
            warnings.warn(
                f"the directory {child} is not a link directory; it was left alone",
                stacklevel=2,
            )
            continue
        shutil.rmtree(child)
        changed = True
    return changed


def _is_link_dir(path: Path) -> bool:
    """Whether a directory holds nothing but links: one this generator made."""
    try:
        children = list(path.iterdir())
    except OSError:
        return False
    return all(child.is_symlink() for child in children)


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
    "FamilyDetection",
    "FieldSource",
    "ModelEvaluationError",
    "ModelMatch",
    "SkippedFamily",
    "build_config",
    "build_entry",
    "detect_families",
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
