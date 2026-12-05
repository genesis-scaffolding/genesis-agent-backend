"""Parsers for the free-form map editors (ADR-059).

A map option is edited as text — one ``key=value`` per line — and
parsed here. The parsers live under ``utils`` because the framework's
configure panel and the ComfyUI plugin's Runtime page both need them,
and ``utils`` is the surface both sides may import (ADR-009).

They live in their own module because the Streamlit page modules that
use them execute top-level code on import: a plain ``import`` of the
page is not a test, so the parser deserves a module of its own.
"""

from __future__ import annotations

import shlex


def parse_key_value_lines(raw: str) -> dict[str, str]:
    """Parse ``key=value`` lines into a dict.

    One mapping per line. ``#`` comments and blank lines are skipped, a
    line without ``=`` is skipped, whitespace around both sides is
    stripped, and matching surrounding quotes are stripped from the
    value. The value is everything after the *first* ``=``, so a value
    may contain ``=``; an empty value is kept, an empty key is not.
    """
    out: dict[str, str] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        out[key] = value
    return out


def parse_extra_env(raw: str) -> dict[str, str]:
    """Parse the env text area into ``KEY=VALUE`` pairs.

    ``FOO=`` (empty after the ``=``) is preserved as an empty string —
    operators sometimes need to set a key to an empty value to clear a
    default the container would otherwise inherit.
    """
    return parse_key_value_lines(raw)


def parse_extra_mounts(raw: str) -> dict[str, str]:
    """Parse the mount text area into a ``container path`` → ``host path`` map.

    Both sides are required: a line with an empty container path or an
    empty host path is skipped.
    """
    return {k: v for k, v in parse_key_value_lines(raw).items() if k and v}


def parse_extra_args(raw: str) -> list[str]:
    """Parse the text area into a list of CLI tokens, one per argv element.

    Each non-blank line is shell-tokenised: ``--reserve-vram 10`` on
    one line becomes ``["--reserve-vram", "10"]``; ``--gpu-only``
    becomes ``["--gpu-only"]``; ``--cache-lru 8`` becomes
    ``["--cache-lru", "8"]``. ``shlex.split`` (posix mode) handles
    quoted values too (``--name "my workflow"`` → three tokens) so
    operators can include spaces inside a flag value if a flag ever
    needs them. Blank lines and lines that are only whitespace
    contribute nothing.

    Tokenising per line (rather than ``shlex.split(raw)``) preserves
    the "one flag per line" mental model the UI exposes, while still
    allowing a flag with its value on one line.
    """
    out: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        out.extend(shlex.split(line, posix=True))
    return out


__all__ = [
    "parse_extra_args",
    "parse_extra_env",
    "parse_extra_mounts",
    "parse_key_value_lines",
]
