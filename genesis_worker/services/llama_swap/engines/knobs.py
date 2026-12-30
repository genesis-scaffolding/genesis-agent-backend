"""The knob vocabulary an engine declares, and the machinery around it.

A knob spec is data: the name, the kind, the values the engine accepts,
the bounds, the help text. The validator checks a payload against that
spec, the resolver layers the values, and the generic form renders from
the same spec — so a knob cannot be shown that the engine would reject.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

KnobKind = Literal["int", "float", "bool", "str", "select", "mapping", "model", "list", "path"]


class FieldSource(StrEnum):
    """Where a resolved knob's effective value came from."""

    OVERRIDE = "override"  # from the per-model override file
    RECIPE = "recipe"  # from the matched recipe
    DEFAULT = "default"  # from the default recipe
    SERVICE = "service"  # from the service-level knob slice
    COMPUTED = "computed"  # the engine's own fallback


class KnobValidationError(ValueError):
    """A knob payload the engine's spec rejects."""


@dataclass(frozen=True)
class EngineKnob:
    """One knob an engine accepts."""

    name: str
    label: str
    kind: KnobKind = "str"
    # The values a ``select`` knob accepts. The engine's own vocabulary.
    vocabulary: tuple[str, ...] = ()
    # The per-value help (radiance's dtype hints).
    hints: Mapping[str, str] = field(default_factory=dict)
    # The nested knobs of a ``model`` knob.
    fields: tuple[EngineKnob, ...] = ()
    minimum: float | None = None
    maximum: float | None = None
    # May be set in the service option slice.
    service_level: bool = True
    # May be overridden per model.
    per_model: bool = True
    help: str = ""
    # Whether the default recipe may supply this knob. The knobs whose
    # value is replaced wholesale (the sampling dict) and the artefact
    # knob do not inherit: the engine's own value outranks the default
    # recipe there.
    cascades_to_default: bool = True


@dataclass(frozen=True)
class EngineKnobSpec:
    """The knobs one engine declares."""

    knobs: tuple[EngineKnob, ...] = ()

    def knob(self, name: str) -> EngineKnob | None:
        return next((item for item in self.knobs if item.name == name), None)

    def names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.knobs)

    def vocabulary(self, name: str) -> tuple[str, ...]:
        knob = self.knob(name)
        return knob.vocabulary if knob is not None else ()


@dataclass(frozen=True)
class KnobLayers:
    """The layers a knob resolves through, highest first.

    ``override`` is the per-model override file, ``recipe`` the matched
    recipe, ``default_recipe`` the default recipe, ``service`` the
    service-level knob slice for the engine type, ``computed`` the
    engine's own fallback.
    """

    override: Mapping[str, Any] = field(default_factory=dict)
    recipe: Mapping[str, Any] = field(default_factory=dict)
    default_recipe: Mapping[str, Any] = field(default_factory=dict)
    service: Mapping[str, Any] = field(default_factory=dict)
    computed: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResolvedKnobs:
    """The resolved knob values and where each of them came from."""

    values: Mapping[str, Any] = field(default_factory=dict)
    provenance: Mapping[str, FieldSource] = field(default_factory=dict)


def validate_knob_value(knob: EngineKnob, value: Any, *, source: str) -> None:
    """Raise :class:`KnobValidationError` when the value breaks the knob's spec."""
    kind = knob.kind
    if kind == "int":
        if not isinstance(value, int) or isinstance(value, bool):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be an integer")
    elif kind == "float":
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be a number")
    elif kind == "bool":
        if not isinstance(value, bool):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be true or false")
    elif kind == "str":
        if not isinstance(value, str):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be a string")
    elif kind == "path":
        if not isinstance(value, str):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be a path")
    elif kind == "select":
        if not isinstance(value, str):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be a string")
        if knob.vocabulary and value not in knob.vocabulary:
            allowed = ", ".join(knob.vocabulary)
            raise KnobValidationError(
                f"{source}: knob {knob.name!r} does not accept {value!r}; allowed: {allowed}"
            )
    elif kind == "mapping":
        if not isinstance(value, Mapping):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be a mapping")
    elif kind == "model":
        if not isinstance(value, Mapping):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be a mapping")
        for key, item in value.items():
            nested = next((f for f in knob.fields if f.name == key), None)
            if nested is None:
                allowed = ", ".join(f.name for f in knob.fields)
                raise KnobValidationError(
                    f"{source}: knob {knob.name!r} does not accept {key!r}; allowed: {allowed}"
                )
            validate_knob_value(nested, item, source=source)
    elif kind == "list":
        if not isinstance(value, (list, tuple)):
            raise KnobValidationError(f"{source}: knob {knob.name!r} must be a list")
    else:  # pragma: no cover — the kind is a Literal, so this cannot happen
        raise KnobValidationError(f"{source}: knob {knob.name!r} has an unknown kind {kind!r}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if knob.minimum is not None and value < knob.minimum:
            raise KnobValidationError(
                f"{source}: knob {knob.name!r} must be at least {knob.minimum}"
            )
        if knob.maximum is not None and value > knob.maximum:
            raise KnobValidationError(
                f"{source}: knob {knob.name!r} must be at most {knob.maximum}"
            )


def validate_knobs(spec: EngineKnobSpec, payload: Mapping[str, Any], *, source: str) -> None:
    """Raise :class:`KnobValidationError` on the first knob the spec rejects.

    A key the spec does not declare is an error: the payload names a knob
    the engine does not have.
    """
    for name, value in payload.items():
        knob = spec.knob(name)
        if knob is None:
            raise KnobValidationError(f"{source}: unknown knob {name!r}")
        validate_knob_value(knob, value, source=source)


def select_knobs(spec: EngineKnobSpec, payload: Mapping[str, Any]) -> dict[str, Any]:
    """The payload's entries the spec declares.

    An untagged recipe may carry knobs for other engines: they are
    ignored for this one rather than rejected.
    """
    return {name: value for name, value in payload.items() if spec.knob(name) is not None}


def resolve_knobs(spec: EngineKnobSpec, layers: KnobLayers) -> ResolvedKnobs:
    """Resolve every knob the spec declares, layer by layer.

    The first layer that carries a value for the knob wins. A layer's
    ``None`` means "not set" and falls through to the next one.
    """
    values: dict[str, Any] = {}
    provenance: dict[str, FieldSource] = {}
    for knob in spec.knobs:
        for source, layer in (
            (FieldSource.OVERRIDE, layers.override),
            (FieldSource.RECIPE, layers.recipe),
            (FieldSource.DEFAULT, layers.default_recipe),
            (FieldSource.SERVICE, layers.service),
            (FieldSource.COMPUTED, layers.computed),
        ):
            if source is FieldSource.DEFAULT and not knob.cascades_to_default:
                continue
            if knob.name not in layer:
                continue
            value = layer[knob.name]
            if value is None:
                continue
            values[knob.name] = value
            provenance[knob.name] = source
            break
    return ResolvedKnobs(values=values, provenance=provenance)


def resolve_paths(values: Mapping[str, Any], spec: EngineKnobSpec, root: Path) -> dict[str, Any]:
    """The ``path`` knobs resolved against the checkout root.

    A relative path names a file in the checkout (the operator's own
    llama-server build, a fork's binary); an absolute path passes through.
    """
    resolved = dict(values)
    for knob in spec.knobs:
        if knob.kind != "path":
            continue
        value = resolved.get(knob.name)
        if not isinstance(value, str) or not value:
            continue
        path = Path(value)
        if not path.is_absolute():
            path = root / path
        resolved[knob.name] = str(path.resolve())
    return resolved


__all__ = [
    "EngineKnob",
    "EngineKnobSpec",
    "FieldSource",
    "KnobKind",
    "KnobLayers",
    "KnobValidationError",
    "ResolvedKnobs",
    "resolve_knobs",
    "resolve_paths",
    "select_knobs",
    "validate_knob_value",
    "validate_knobs",
]
