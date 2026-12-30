"""The engine-selection cascade: which engine option serves a model.

Pure: values in, value out. No I/O, no globals, no service access.
The decision order is the per-model override, then the recipe's engine
tag, then the service-level choice for the model kind, then the
automatic pick by hardware affinity.

A choice the recipe's engine tag set aside is reported twice: as a
Python warning and in the selection's own warnings.
"""

from __future__ import annotations

import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from ....contracts import ComputeDevice, GpuDevice
from .base import EngineOption

SelectionSource = Literal["override", "recipe", "service", "default"]

# The accelerator vendors each backend affinity serves. The CPU build
# runs on any device, so it is the fallback rather than a vendor match.
BACKEND_VENDORS: Mapping[str, tuple[str, ...]] = {
    "cuda": ("nvidia",),
    "vulkan": ("amd", "intel"),
    "rocm": ("amd",),
}

# The backends the affinity table knows. An option naming another one
# is affinity-ineligible for every device, so a record may not name it.
KNOWN_BACKENDS: frozenset[str] = frozenset({*BACKEND_VENDORS, "cpu"})

# Affinity tiers, best first. ``ANY`` means the host said nothing, so
# every option ranks the same and the install state decides.
_TIER_ANY = 0
_TIER_EXACT = 1
_TIER_CPU = 2
_TIER_NONE = 3


@dataclass(frozen=True)
class EngineSelection:
    """The chosen engine option, where the choice came from, and why."""

    option: EngineOption | None
    source: SelectionSource
    error: str | None = None
    warnings: tuple[str, ...] = ()


class EngineSelectionError(RuntimeError):
    """The engine choice could not be honoured; the model is skipped."""


def select_engine_option(
    *,
    model_kind: str,
    options: Sequence[EngineOption],
    device: ComputeDevice | None,
    override_key: str | None,
    recipe_type: str | None,
    service_keys: Mapping[str, str],
    recipe_name: str | None = None,
) -> EngineSelection:
    """The engine option that serves a model of this kind.

    ``override_key`` is the per-model choice, ``recipe_type`` the
    recipe's engine tag, ``recipe_name`` the recipe's name (the
    warning names it), ``service_keys`` the service-level choice per
    model kind.

    The per-model override wins, across engines too: it is the
    operator's explicit choice for this model, and the recipe's engine
    tag is set aside with a warning. The recipe's engine tag narrows
    the candidates otherwise, and a service-level choice that names an
    option of another engine is set aside too.
    """
    candidates = [option for option in options if model_kind in option.model_kinds]

    if override_key:
        match = _by_key(candidates, override_key)
        if match is not None:
            conflict = _conflict(recipe_name, recipe_type, match)
            if conflict:
                warnings.warn(conflict, stacklevel=2)
            return _explicit(match, "override", device, set_aside=(conflict,) if conflict else ())
        return EngineSelection(
            None,
            "override",
            error=_override_error(override_key, candidates, options, model_kind),
        )

    pool = candidates
    source: SelectionSource = "default"
    if recipe_type:
        pool = [option for option in candidates if option.engine_type == recipe_type]
        source = "recipe"
        if not pool:
            return EngineSelection(
                None,
                "recipe",
                error=f"no {recipe_type} engine option serves {model_kind} models",
            )

    set_aside: tuple[str, ...] = ()

    service_key = service_keys.get(model_kind)
    if service_key:
        match = _by_key(pool, service_key)
        if match is not None:
            return _explicit(match, "service", device, set_aside=set_aside)
        if _by_key(candidates, service_key) is not None:
            message = _set_aside(recipe_name, recipe_type, service_key, "service-level choice")
            warnings.warn(message, stacklevel=2)
            set_aside = (*set_aside, message)

    if not pool:
        return EngineSelection(
            None,
            source,
            error=f"no eligible engine option for a {model_kind} model on this host",
        )

    eligible = [option for option in pool if _affinity_tier(option, device) < _TIER_NONE]
    if not eligible:
        return EngineSelection(
            None,
            source,
            error=f"no eligible engine option for a {model_kind} model on this host",
        )

    best = min(
        eligible,
        key=lambda option: (
            _affinity_tier(option, device),
            0 if option.identity is not None else 1,
            option.order,
        ),
    )
    if best.identity is None:
        return EngineSelection(
            best,
            source,
            error=f"install {best.name} via the Binaries page",
            warnings=set_aside,
        )
    return EngineSelection(best, source, warnings=set_aside)


def _by_key(options: Sequence[EngineOption], key: str) -> EngineOption | None:
    return next((option for option in options if option.key == key), None)


def _override_error(
    key: str,
    candidates: Sequence[EngineOption],
    options: Sequence[EngineOption],
    model_kind: str,
) -> str:
    if any(option.key == key for option in options):
        return f"the engine option {key!r} does not serve {model_kind} models"
    return f"unknown engine option {key!r}"


def _set_aside(
    recipe_name: str | None,
    recipe_type: str | None,
    choice: str,
    kind: str,
) -> str:
    """The warning: the recipe's engine tag set the operator's choice aside."""
    recipe = f"the recipe {recipe_name!r}" if recipe_name else "the recipe"
    engine = f"the {recipe_type!r} engine" if recipe_type else "the recipe's engine"
    return f"{recipe} targets {engine}, so the {kind} {choice!r} was set aside"


def _conflict(
    recipe_name: str | None,
    recipe_type: str | None,
    option: EngineOption,
) -> str:
    """The warning: the recipe's engine tag and the chosen engine disagree.

    The per-model override wins, so the recipe's engine tag is the one
    set aside: the knobs it carries belong to the engine that was not
    selected and are dropped. Empty when the two agree.
    """
    if not recipe_type or recipe_type == option.engine_type:
        return ""
    recipe = f"the recipe {recipe_name!r}" if recipe_name else "the recipe"
    engine = f"the {recipe_type!r} engine" if recipe_type else "the recipe's engine"
    chosen = option.key or option.name
    return (
        f"{recipe} targets {engine}, but the {option.engine_type!r} engine was selected "
        f"(option {chosen!r}): the recipe's engine tag was set aside"
    )


def _explicit(
    option: EngineOption,
    source: SelectionSource,
    device: ComputeDevice | None,
    set_aside: tuple[str, ...] = (),
) -> EngineSelection:
    """An explicit choice: honoured even when the hardware disagrees."""
    if _affinity_tier(option, device) == _TIER_NONE:
        set_aside = (
            *set_aside,
            f"the {option.name} engine option does not match this host's accelerator",
        )
    if option.identity is None:
        return EngineSelection(
            option,
            source,
            error=f"install {option.name} via the Binaries page",
            warnings=set_aside,
        )
    return EngineSelection(option, source, warnings=set_aside)


def _affinity_tier(option: EngineOption, device: ComputeDevice | None) -> int:
    """How well the option's backend fits the device. Lower is better."""
    if device is None:
        return _TIER_ANY
    backend = option.backend
    if backend is None:
        return _TIER_NONE
    vendor = _vendor(device)
    if backend == "cpu":
        return _TIER_EXACT if vendor == "cpu" else _TIER_CPU
    if vendor in BACKEND_VENDORS.get(backend, ()):
        return _TIER_EXACT
    return _TIER_NONE


def _vendor(device: ComputeDevice) -> str:
    if isinstance(device, GpuDevice):
        return device.vendor
    return "cpu"


__all__ = [
    "BACKEND_VENDORS",
    "KNOWN_BACKENDS",
    "EngineSelection",
    "EngineSelectionError",
    "SelectionSource",
    "select_engine_option",
]
