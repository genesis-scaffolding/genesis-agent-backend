"""Shard families: the split-GGUF grouping the acquire flow and the generator share.

llama.cpp derives a split model's siblings from the file it is given: the
first shard must be named ``<prefix>-00001-of-000NN.gguf`` and its
siblings must sit beside it under the same prefix. This module owns the
one convention both sides use to find those siblings.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

SHARD_RE = re.compile(
    r"^(?P<prefix>.+)-(?P<number>\d{5})-of-(?P<count>\d{5})\.gguf$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ShardCandidate:
    """A weight file offered to the grouping."""

    path: Path
    name: str
    bytes: int


@dataclass(frozen=True)
class ShardFile:
    """One file of a family: where it is, what it is called, which one it is."""

    path: Path
    name: str
    number: int
    bytes: int


@dataclass(frozen=True)
class ShardFamily:
    """One servable model: the weight files that belong together."""

    stem: str
    count: int
    shards: tuple[ShardFile, ...]
    # Why the family cannot be served, when it cannot. An incomplete
    # family (a shard missing from the vault) carries the name of the
    # missing shard.
    error: str | None = None

    @property
    def complete(self) -> bool:
        """True iff every declared shard is on disk."""
        return len(self.shards) == self.count

    @property
    def bytes(self) -> int:
        """The family's weight size: the sum over its shards."""
        return sum(shard.bytes for shard in self.shards)


@dataclass(frozen=True)
class ShardGrouping:
    """The families the weight files group into, with the problems found."""

    families: tuple[ShardFamily, ...]
    warnings: tuple[str, ...] = ()


def shard_stem(name: str) -> str:
    """The stem of a weight file: its basename minus the shard suffix.

    A shard's stem is what llama.cpp derives its siblings from, and it
    separates the quantisation variants of one repo.
    """
    base = Path(name).name
    match = SHARD_RE.match(base)
    if match is not None:
        return match.group("prefix")
    return Path(base).stem


def group_shards(candidates: Iterable[ShardCandidate]) -> ShardGrouping:
    """Group weight files into the families the engine serves.

    The family key is the stem and the declared shard count. A file that
    is not a shard is a family of one. A family holding two files of the
    same name keeps the first and drops the second with a warning; a
    family missing a shard carries the error that names it.
    """
    buckets: dict[tuple[str, int], list[ShardFile]] = {}
    for candidate in candidates:
        base = Path(candidate.name).name
        match = SHARD_RE.match(base)
        if match is None:
            stem = Path(base).stem
            number = 1
            count = 1
        else:
            stem = match.group("prefix")
            number = int(match.group("number"))
            count = int(match.group("count"))
        buckets.setdefault((stem, count), []).append(
            ShardFile(
                path=candidate.path,
                name=base,
                number=number,
                bytes=candidate.bytes,
            )
        )

    families: list[ShardFamily] = []
    warnings: list[str] = []
    for (stem, count), shards in sorted(buckets.items()):
        kept: list[ShardFile] = []
        seen: set[str] = set()
        for shard in sorted(shards, key=lambda item: item.number):
            if shard.name in seen:
                warnings.append(f"{stem}: {shard.name} is a duplicate name, the first one wins")
                continue
            seen.add(shard.name)
            kept.append(shard)
        family = ShardFamily(stem=stem, count=count, shards=tuple(kept))
        if not family.complete:
            present = {shard.number for shard in family.shards}
            missing = next(number for number in range(1, count + 1) if number not in present)
            family = replace(family, error=f"shard {missing} of {count} is missing")
        families.append(family)
    return ShardGrouping(families=tuple(families), warnings=tuple(warnings))


__all__ = [
    "SHARD_RE",
    "ShardCandidate",
    "ShardFamily",
    "ShardFile",
    "ShardGrouping",
    "group_shards",
    "shard_stem",
]
