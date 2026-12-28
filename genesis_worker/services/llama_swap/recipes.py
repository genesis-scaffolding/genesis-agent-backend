"""Recipes: pydantic schema, loader, longest-match resolver.

Loaded from two sources, in order: the bundled ``data/recipes.yaml`` and an
optional user overlay beside the generated config. Each recipe carries its
``source`` (which file it came from) so provenance rides the resolver.

A recipe names the engine type it configures and carries that engine's
knobs. The payload is engine-agnostic: the core never names a knob, the
engine's own spec validates it.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

from ...contracts.host import ComputeDevice
from .engines import engine_types_for_kind, known_engine_types
from .engines.base import ModelKind

BUNDLED_RECIPES_PATH = Path(__file__).parent / "data" / "recipes.yaml"

# The engine tags the pre-registry recipes used. A recipe that still
# carries one is migrated on load.
_LEGACY_ENGINE_TAGS: dict[str, str] = {
    "llama_server": "llama-server",
}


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
    """One recipe entry: the engine type it configures and its knobs."""

    name: str
    source: str = "bundled"  # "bundled" | "override" — set at load/merge time
    match: str | None = None
    # The engine type this recipe configures. It gates which models the
    # recipe applies to: the engine's module declares the model kinds it
    # serves. ``None`` = the recipe applies to every kind.
    engine: str | None = None
    # The engine's knobs. The module validates them against its own spec.
    knobs: dict[str, Any] = Field(default_factory=dict)
    # Accepted reasoning_effort values of the model's chat template (e.g.
    # [none, minimal, low, high, xhigh]). Engine-agnostic core metadata:
    # consumed by the pi export (thinkingLevelMap) only; llama-swap never
    # sees it. Unset means the exporter default applies.
    reasoning_effort: list[str] | None = Field(default=None, min_length=1)
    # Pin a compute device for this model. ``None`` inherits from the
    # service-level ``default_device`` (or the smart auto-pick).
    # ADR-039.
    device: ComputeDevice | None = None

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

    @model_validator(mode="before")
    @classmethod
    def _migrate_engine_tag(cls, data: Any) -> Any:
        """The pre-registry engine tags become engine types."""
        if isinstance(data, dict):
            engine = data.get("engine")
            if isinstance(engine, str):
                migrated = _LEGACY_ENGINE_TAGS.get(engine, engine)
                if migrated != engine:
                    data = {**data, "engine": migrated}
        return data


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
            _check_engine_type(r)
            if r.match is None or not str(r.match).strip():
                default = r
            else:
                matchable.append(r)
        return cls(default=default, matchable=matchable)

    def resolve(
        self,
        model_name: str,
        *,
        model_kind: ModelKind | None = None,
        preferred_engine: str | None = None,
    ) -> ResolvedRecipes:
        """Return which recipes match this model and which keyword won.

        A recipe tagged with an engine type applies to the model kinds
        that engine's module serves. Untagged recipes apply to every kind.
        Omitting ``model_kind`` preserves the historical behaviour of
        considering every recipe.

        A family is served by one engine: recipes naming different
        engines compete and one of them wins (see
        :func:`_one_engine_per_family`). ``preferred_engine`` is the
        engine the cascade would pick for this kind with no recipe
        narrowing; it decides a tie between equally specific recipes.
        """
        base = model_name.split("/", 1)[-1] if "/" in model_name else model_name
        norm_model = _normalize(base)
        allowed = engine_types_for_kind(model_kind.value) if model_kind is not None else None

        matched: list[tuple[Recipe, str]] = []
        for recipe in self.matchable:
            if allowed is not None and recipe.engine is not None and recipe.engine not in allowed:
                continue
            kw_field = (recipe.match or "").strip()
            if not kw_field:
                continue
            kw = _normalize(kw_field)
            if kw and kw in norm_model:
                matched.append((recipe, kw))

        if not matched:
            if self.default is None or (
                allowed is not None
                and self.default.engine is not None
                and self.default.engine not in allowed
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

        survivors = _one_engine_per_family(
            [(r, kw) for r, kw in matched if kw in kept],
            preferred_engine=preferred_engine,
        )
        # winner_keyword is the longest keyword among the survivors;
        # winner_recipe is the first recipe whose keyword equals it.
        winner_kw = max(kw for _, kw in survivors)
        winner_recipe = next(r for r, kw in survivors if kw == winner_kw)

        return ResolvedRecipes(
            matched=[r for r, _ in survivors],
            winner_keyword=winner_kw,
            winner_recipe=winner_recipe,
        )


def _one_engine_per_family(
    pairs: list[tuple[Recipe, str]],
    *,
    preferred_engine: str | None,
) -> list[tuple[Recipe, str]]:
    """The recipes that serve one family: one engine's worth.

    A family is one entry in the config, so it is served by one engine.
    Recipes naming the same engine are siblings — different use-case
    variants of one family on one engine — and all of them serve it.
    Recipes naming different engines compete: the most specific match
    wins, a recipe naming an engine beats one naming none, and a tie
    goes to the engine the cascade would pick, then to the declaration
    order.

    The recipes that lose are set aside, with a warning.
    """
    groups: dict[str | None, list[tuple[Recipe, str]]] = {}
    order: dict[str | None, int] = {}
    for index, (recipe, kw) in enumerate(pairs):
        groups.setdefault(recipe.engine, []).append((recipe, kw))
        order.setdefault(recipe.engine, index)
    if len(groups) <= 1:
        return pairs

    winner = min(
        groups,
        key=lambda engine: _group_rank(engine, groups[engine], order[engine], preferred_engine),
    )
    survivors = [pair for pair in pairs if pair[0].engine == winner]
    dropped = [recipe for recipe, _ in pairs if recipe.engine != winner]
    warnings.warn(
        _set_aside(dropped, winner),
        stacklevel=2,
    )
    return survivors


def _group_rank(
    engine: str | None,
    items: list[tuple[Recipe, str]],
    order: int,
    preferred_engine: str | None,
) -> tuple[int, int, int, int]:
    """How a group of recipes ranks: the most specific match wins."""
    longest = max(len(kw) for _, kw in items)
    return (
        -longest,
        0 if engine is not None else 1,
        0 if preferred_engine is not None and engine == preferred_engine else 1,
        order,
    )


def _set_aside(dropped: list[Recipe], winner: str | None) -> str:
    """The warning: the family's other engines were set aside."""
    names = ", ".join(repr(recipe.name) for recipe in dropped)
    one = len(dropped) == 1
    subject = "the recipe" if one else "the recipes"
    verb = "names" if one else "name"
    aside = "it was set aside" if one else "they were set aside"
    served = f"the {winner!r} engine" if winner is not None else "the engine the cascade picks"
    return (
        f"{subject} {names} {verb} another engine, so {aside}: "
        f"the family is served by {served} (one entry per family)"
    )


def _check_engine_type(recipe: Recipe) -> None:
    """The recipe's engine type must be one the registry knows."""
    if recipe.engine is None:
        return
    if recipe.engine not in known_engine_types():
        known = ", ".join(known_engine_types())
        raise ValueError(
            f"recipe {recipe.name!r} names the unknown engine type {recipe.engine!r}; "
            f"known types: {known}"
        )


def recipe_engine_type(recipe: Recipe) -> str | None:
    """The engine type a recipe names.

    ``None`` when the recipe names no engine.
    """
    return recipe.engine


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
