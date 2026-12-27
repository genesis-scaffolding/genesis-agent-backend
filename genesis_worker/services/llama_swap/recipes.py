"""Recipes: pydantic schema, loader, longest-match resolver.

Loaded from two sources, in order: the bundled ``data/recipes.yaml`` and an
optional user overlay beside the generated config. Each recipe carries its
``source`` (which file it came from) so provenance rides the resolver.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

from ...contracts.host import ComputeDevice
from .engines.base import ModelKind
from .engines.radiance import KvCacheDtype

BUNDLED_RECIPES_PATH = Path(__file__).parent / "data" / "recipes.yaml"

# The recipe's engine tag, in the vocabulary the bundled recipes use.
# The engine-type migration replaces the tag with the engine type; until
# then the tag names the model kind the recipe applies to.
_RECIPE_ENGINE_TAGS: Mapping[ModelKind, str] = {
    ModelKind.GGUF: "llama_server",
    ModelKind.RAD: "radiance",
}

# The engine type each recipe tag names, in the registry's vocabulary.
# The recipe migration (the knob payload) replaces the tag with the
# engine type itself and drops this map.
_TAG_ENGINE_TYPES: Mapping[str, str] = {
    "llama_server": "llama-server",
    "radiance": "radiance",
}


class RadianceRecipe(BaseModel):
    """Tuning profile for a radiance model family."""

    tp: int | None = Field(default=None, ge=1)
    max_model_len: int | None = Field(default=None, ge=0)
    max_num_seqs: int | None = Field(default=None, ge=1)
    kv_cache_dtype: KvCacheDtype | None = None
    gpu_headroom_mib: int | None = Field(default=None, ge=0)
    # Radiance settings this plugin does not model, as the YAML keys of the
    # model's entry.
    extra_config: dict[str, Any] = Field(default_factory=dict)


class RecipesStore:
    """Lazily loads and caches merged :class:`Recipes` from ordered paths.

    ``paths[0]`` is the base (bundled) doc; each subsequent path is an
    overlay applied in order. Missing overlays are skipped; a missing base
    file or a present file that fails YAML/schema parsing is a hard error.
    """

    def __init__(self, paths: list[Path]) -> None:
        self.paths = tuple(paths)
        self._cached: Recipes | None = None

    def load(self) -> Recipes:
        if self._cached is None:
            self._cached = self._load_all()
        return self._cached

    def _load_all(self) -> Recipes:
        merged = self._load_doc(self.paths[0], "bundled")
        for path in self.paths[1:]:
            if not path.exists():
                continue
            merged = merge_recipes(merged, self._load_doc(path, "override"))
        return merged

    @staticmethod
    def _load_doc(path: Path, source: str) -> Recipes:
        try:
            return Recipes.load(path, source=source)
        except (yaml.YAMLError, ValidationError, OSError) as exc:
            raise RuntimeError(f"recipes file {path}: {exc}") from exc

    def reload(self) -> Recipes:
        self._cached = None
        return self.load()


class RecipesOverlayStore:
    """Read/write helper for the user recipe overlay file.

    The store manages a single YAML file that holds an overlay ``recipes``
    mapping. It is write-only for the UI; loading/merging remains in
    :class:`RecipesStore`.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, dict]:
        if not self.path.is_file():
            return {}
        raw = yaml.safe_load(self.path.read_text()) or {}
        return raw.get("recipes", {}) or {}

    def save(self, data: dict[str, dict]) -> None:
        payload = {"recipes": data}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(yaml.safe_dump(payload, sort_keys=False))
        tmp.replace(self.path)

    def update_recipe(self, name: str, body: dict) -> None:
        data = self.load()
        Recipe(name=name, **body)
        data[name] = body
        self.save(data)

    def delete_recipe(self, name: str) -> None:
        data = self.load()
        data.pop(name, None)
        self.save(data)


class Recipe(BaseModel):
    """One recipe entry, plus the recipe's name as a field."""

    name: str
    source: str = "bundled"  # "bundled" | "override" — set at load/merge time
    match: str | None = None
    # The engine tag: the model kind this recipe applies to. It becomes
    # the engine type when the recipe payload migrates.
    engine: str | None = None
    binary: str | None = None
    sampling: dict[str, Any] = Field(default_factory=dict)
    chat_template_file: str | None = None
    chat_template_kwargs: dict[str, Any] = Field(default_factory=dict)
    parallel: int | None = None
    spec: dict[str, Any] | None = None
    extra_flags: list[str] = Field(default_factory=list)
    kv_cache: str | None = None
    mmproj_offload: bool | None = None
    ctx_min: int | None = None
    ctx_size: int | None = None
    reasoning_budget: int | None = None
    reasoning_budget_message: str | None = None
    # Accepted reasoning_effort values of the model's chat template (e.g.
    # [none, minimal, low, high, xhigh]). Engine-agnostic core metadata:
    # consumed by the pi export (thinkingLevelMap) only; llama-swap never
    # sees it. Unset means the exporter default applies.
    reasoning_effort: list[str] | None = Field(default=None, min_length=1)
    # Pin a compute device for this model. ``None`` inherits from the
    # service-level ``default_device`` (or the smart auto-pick).
    # ADR-039.
    device: ComputeDevice | None = None
    radiance: RadianceRecipe | None = None

    @model_validator(mode="after")
    def _check_reasoning_effort(self) -> Recipe:
        if self.reasoning_effort is None:
            return self
        if any(v != str(v).lower() for v in self.reasoning_effort):
            raise ValueError("reasoning_effort values must be lowercase")
        lowered = [str(v).lower() for v in self.reasoning_effort]
        if len(set(lowered)) != len(lowered):
            raise ValueError("reasoning_effort must not contain duplicates")
        return self


class Recipes(BaseModel):
    """The full recipes.yaml: a default recipe plus matchable recipes."""

    default: Recipe | None = None
    matchable: list[Recipe] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, data: Any) -> Any:
        """Allow constructing from a dict-of-dicts as well as a model."""
        return data

    @classmethod
    def load(cls, path: Path, source: str = "bundled") -> Recipes:
        """Load recipes.yaml and split into default + matchable."""
        raw = yaml.safe_load(path.read_text())
        rec_dict = (raw or {}).get("recipes", {})
        default = None
        matchable: list[Recipe] = []
        for name, body in rec_dict.items():
            body = dict(body or {})
            body.pop("source", None)  # source is stamped, never user-set
            r = Recipe(name=name, source=source, **body)
            if r.match is None or not str(r.match).strip():
                default = r
            else:
                matchable.append(r)
        return cls(default=default, matchable=matchable)

    def resolve(self, model_name: str, *, model_kind: ModelKind | None = None) -> ResolvedRecipes:
        """Return which recipes match this model and which keyword won.

        When ``model_kind`` is supplied, recipes tagged for another kind
        are excluded before the longest-match rule. Untagged recipes apply
        to every kind. Omitting ``model_kind`` preserves the historical
        behaviour of considering every recipe.
        """
        base = model_name.split("/", 1)[-1] if "/" in model_name else model_name
        norm_model = _normalize(base)
        tag = _RECIPE_ENGINE_TAGS.get(model_kind) if model_kind is not None else None

        matched: list[tuple[Recipe, str]] = []
        for recipe in self.matchable:
            if tag is not None and recipe.engine is not None and recipe.engine != tag:
                continue
            kw_field = (recipe.match or "").strip()
            if not kw_field:
                continue
            kw = _normalize(kw_field)
            if kw and kw in norm_model:
                matched.append((recipe, kw))

        if not matched:
            if self.default is None or (
                tag is not None and self.default.engine is not None and self.default.engine != tag
            ):
                return ResolvedRecipes(matched=[], winner_keyword="", winner_recipe=None)
            return ResolvedRecipes(
                matched=[self.default],
                winner_keyword="default",
                winner_recipe=self.default,
            )

        # Substring shadowing: keep only the longest keyword(s).
        keywords = sorted({kw for _, kw in matched}, key=len, reverse=True)
        kept: set[str] = set()
        for kw in keywords:
            if not any(kw in kept_kw for kept_kw in kept):
                kept.add(kw)
        # winner_keyword is the longest kept; winner_recipe is the first
        # recipe whose keyword equals the winner.
        winner_kw = next(iter(kept))
        winner_recipe = next(r for r, kw in matched if kw == winner_kw)

        return ResolvedRecipes(
            matched=[r for r, kw in matched if kw in kept],
            winner_keyword=winner_kw,
            winner_recipe=winner_recipe,
        )


def recipe_engine_type(recipe: Recipe) -> str | None:
    """The engine type a recipe names, in the registry's vocabulary.

    ``None`` when the recipe names no engine or names one the registry
    does not know.
    """
    if recipe.engine is None:
        return None
    return _TAG_ENGINE_TYPES.get(recipe.engine)


def merge_recipes(base: Recipes, overlay: Recipes) -> Recipes:
    """Merge two recipe sets, recipe-level: overlay wins on name collision.

    Base order is preserved; overlay recipes with new names are appended in
    document order. The overlay's default replaces the base's.
    """
    by_name: dict[str, Recipe] = {r.name: r for r in base.matchable}
    for recipe in overlay.matchable:
        by_name[recipe.name] = recipe
    base_names = {r.name for r in base.matchable}
    matchable = [by_name[r.name] for r in base.matchable] + [
        r for name, r in by_name.items() if name not in base_names
    ]
    default = overlay.default if overlay.default is not None else base.default
    return Recipes(default=default, matchable=matchable)


@dataclass(frozen=True)
class ResolvedRecipes:
    """Resolver output: which recipes matched, and which keyword won.

    ``winner_recipe`` is the recipe whose cascade should be applied for
    fields not overridden by the user. The Config Editor (spec-003)
    uses ``winner_keyword`` to render "from recipe: <name>" badges in
    the UI.
    """

    matched: list[Recipe]
    winner_keyword: str
    winner_recipe: Recipe | None


def _normalize(s: str) -> str:
    """Lowercase + strip hyphens / underscores / dots.

    Stripping dots lets ``qwen3.6`` match ``Qwen3.6-35B-A3B`` after
    normalization; qwen3.5 and qwen3.6 still stay distinct because
    the digits differ.
    """
    return s.lower().replace("-", "").replace("_", "").replace(".", "")


def load_overlay_recipes(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    raw = yaml.safe_load(path.read_text()) or {}
    return raw.get("recipes", {}) or {}


def save_recipe_to_overlay(path: Path, name: str, body: dict) -> None:
    data = load_overlay_recipes(path)
    Recipe(name=name, **body)
    data[name] = body
    payload = {"recipes": data}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(yaml.safe_dump(payload, sort_keys=False))
    tmp.replace(path)


def delete_recipe_from_overlay(path: Path, name: str) -> None:
    data = load_overlay_recipes(path)
    data.pop(name, None)
    payload = {"recipes": data}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(yaml.safe_dump(payload, sort_keys=False))
    tmp.replace(path)


__all__ = [
    "BUNDLED_RECIPES_PATH",
    "RadianceRecipe",
    "Recipe",
    "Recipes",
    "RecipesOverlayStore",
    "RecipesStore",
    "ResolvedRecipes",
    "delete_recipe_from_overlay",
    "load_overlay_recipes",
    "merge_recipes",
    "recipe_engine_type",
    "save_recipe_to_overlay",
]
