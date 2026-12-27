"""The engine types this plugin knows, and the acquisition kinds each accepts.

The engine type is the second discriminator on a record: ``kind`` says
how the artefact is acquired, ``engine`` says how it is run. A module may
restrict the kinds it accepts — radiance has no host-binary deployment —
so the pairing is part of the engine's declaration.

The registry that owns the engine modules (ADR-060) replaces this table;
until then it is the source of truth for the record validation.
"""

from __future__ import annotations

from typing import Final

ENGINE_TYPES: Final[dict[str, tuple[str, ...]]] = {
    "llama-server": ("github_release", "docker_image"),
    "radiance": ("docker_image",),
}

__all__ = ["ENGINE_TYPES"]
