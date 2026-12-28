"""The engine-module registry: engine type -> module.

Every module in this package that exposes a module-level
``ENGINE_MODULE`` is registered under that module's engine type.
Discovery is by package scan, in sorted module order, so the registry
is deterministic. Adding an engine is: write the module, drop it in
here, add a YAML record. No core logic changes.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
from collections.abc import Mapping
from types import ModuleType

from .base import EngineModule


class UnknownEngineType(LookupError):
    """Raised when an engine type is not registered."""


class EngineRegistry:
    """The engine modules this plugin knows, keyed by engine type."""

    def __init__(self, package: ModuleType | None = None) -> None:
        self._package = package if package is not None else sys.modules[__name__]
        self._modules: dict[str, EngineModule] = {}
        self._errors: dict[str, str] = {}
        self._discovered = False

    def discover(self) -> None:
        """Scan the package for engine modules and register them.

        A module that fails to import is recorded, not fatal: one broken
        engine must not take the whole registry down.
        """
        self._discovered = True
        for name in self._module_names():
            module = self._import(name)
            if module is None:
                continue
            candidate = getattr(module, "ENGINE_MODULE", None)
            if candidate is None:
                continue
            if not isinstance(candidate, EngineModule):
                self._errors[name] = "ENGINE_MODULE is not an EngineModule"
                continue
            existing = self._modules.get(candidate.engine_type)
            if existing is candidate:
                continue
            if existing is not None:
                self._errors[name] = f"engine type {candidate.engine_type!r} is already registered"
                continue
            self.register(candidate)

    def register(self, module: EngineModule) -> None:
        """Register an engine module under its engine type."""
        engine_type = module.engine_type
        if engine_type in self._modules:
            raise ValueError(f"engine type {engine_type!r} is already registered")
        self._modules[engine_type] = module

    def module(self, engine_type: str) -> EngineModule:
        """The module for an engine type. Raises :class:`UnknownEngineType`."""
        self._ensure_discovered()
        try:
            return self._modules[engine_type]
        except KeyError:
            known = ", ".join(self.known_types())
            raise UnknownEngineType(
                f"unknown engine type {engine_type!r}; known types: {known}"
            ) from None

    def known_types(self) -> tuple[str, ...]:
        """The registered engine types, sorted."""
        self._ensure_discovered()
        return tuple(sorted(self._modules))

    def modules_for_kind(self, model_kind: str) -> tuple[EngineModule, ...]:
        """The modules that serve a model kind, in registration order."""
        self._ensure_discovered()
        return tuple(
            module for module in self._modules.values() if model_kind in module.model_kinds
        )

    def errors(self) -> Mapping[str, str]:
        """The modules that failed to load, and why."""
        self._ensure_discovered()
        return dict(self._errors)

    def _module_names(self) -> list[str]:
        return sorted(
            name
            for _finder, name, is_package in pkgutil.iter_modules(self._package.__path__)
            if not is_package
        )

    def _import(self, name: str) -> ModuleType | None:
        try:
            return importlib.import_module(f"{self._package.__name__}.{name}")
        except Exception as exc:  # noqa: BLE001 — a broken module must not take the registry down
            self._errors[name] = f"{type(exc).__name__}: {exc}"
            return None

    def _ensure_discovered(self) -> None:
        if not self._discovered:
            self.discover()


_REGISTRY = EngineRegistry()


def register(module: EngineModule) -> None:
    """Register an engine module under its engine type."""
    _REGISTRY.register(module)


def engine_module(engine_type: str) -> EngineModule:
    """The module for an engine type. Raises :class:`UnknownEngineType`."""
    return _REGISTRY.module(engine_type)


def known_engine_types() -> tuple[str, ...]:
    """The registered engine types, sorted."""
    return _REGISTRY.known_types()


def engine_module_for_kind(model_kind: str) -> EngineModule | None:
    """The module that serves a model kind, when exactly one does.

    The mapping kind → eligible engine types comes from the registry,
    not from a table in the core.
    """
    matches = _REGISTRY.modules_for_kind(model_kind)
    return matches[0] if len(matches) == 1 else None


def engine_types_for_kind(model_kind: str) -> tuple[str, ...]:
    """The engine types that serve a model kind, in registration order."""
    return tuple(module.engine_type for module in _REGISTRY.modules_for_kind(model_kind))


def engine_modules_for_kind(model_kind: str) -> tuple[EngineModule, ...]:
    """The engine modules that serve a model kind, in registration order."""
    return _REGISTRY.modules_for_kind(model_kind)


def discovery_errors() -> Mapping[str, str]:
    """The engine modules that failed to load, and why."""
    return _REGISTRY.errors()


def engine_acquisition_kinds() -> Mapping[str, tuple[str, ...]]:
    """The acquisition kinds each registered engine accepts."""
    return {
        engine_type: _REGISTRY.module(engine_type).acquisition_kinds
        for engine_type in known_engine_types()
    }


__all__ = [
    "EngineRegistry",
    "UnknownEngineType",
    "discovery_errors",
    "engine_acquisition_kinds",
    "engine_module",
    "engine_module_for_kind",
    "engine_modules_for_kind",
    "engine_types_for_kind",
    "known_engine_types",
    "register",
]
