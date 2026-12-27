"""The knob vocabulary an engine declares.

A knob spec is data: the name, the kind, the values the engine
accepts, the help text. The validation and the layer resolver join it
when the knob machinery lands; the generic form is rendered from it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

KnobKind = Literal["int", "float", "bool", "str", "select", "mapping", "model", "list"]


class FieldSource(StrEnum):
    """Where a resolved knob's effective value came from."""

    OVERRIDE = "override"  # from the per-model override file
    RECIPE = "recipe"  # from the matched recipe
    DEFAULT = "default"  # from the default recipe
    COMPUTED = "computed"  # the engine's own fallback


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


__all__ = ["EngineKnob", "EngineKnobSpec", "FieldSource", "KnobKind"]
