"""Declarative installable records and seed/override merging.

A record carries two independent discriminators. ``kind`` (on the
subclasses) picks the acquisition — how the artefact is fetched and
installed, which is the factory's business. ``engine`` picks the engine
type — how the artefact is run once acquired, which is the engine
registry's business. They compose: a record can be pulled as a container
image and run as an engine, or fetched from a GitHub release and run as
one.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter


class InstallableBase(BaseModel):
    name: str
    label: str | None = None
    enabled: bool = True
    primary: bool = False
    # The engine type this record runs as; None = not an engine (the proxy).
    engine: str | None = None
    # The selection key: the variant this record answers to.
    variant: str | None = None
    # The accelerator affinity.
    backend: str | None = None


class GithubReleaseRecord(InstallableBase):
    kind: Literal["github_release"] = "github_release"
    repo: str
    asset_pattern: str
    binary_name: str = "llama-server"
    checksums_asset_suffix: str | None = None
    source_url: str | None = None


class DockerImageRecord(InstallableBase):
    kind: Literal["docker_image"] = "docker_image"
    image: str
    # Comma-separated globs: a tag matching any of them is offered.
    tag_pattern: str | None = None
    default_tag: str = "latest"


InstallableRecord = Annotated[
    GithubReleaseRecord | DockerImageRecord,
    Field(discriminator="kind"),
]

InstallableRecordAdapter: TypeAdapter[InstallableRecord] = TypeAdapter(InstallableRecord)


def parse_installable_record(value: object) -> InstallableRecord:
    """Validate one plain record object against the discriminated union."""
    return InstallableRecordAdapter.validate_python(value)


def merge_records(
    seeds: Sequence[InstallableRecord],
    overrides: Sequence[InstallableRecord],
) -> list[InstallableRecord]:
    """Merge seed and user records by name without mutating either input."""
    override_by_name = {record.name: record for record in overrides}
    seed_names = {record.name for record in seeds}
    merged = [override_by_name.get(record.name, record) for record in seeds]
    unknown_names = dict.fromkeys(
        record.name for record in overrides if record.name not in seed_names
    )
    merged.extend(override_by_name[name] for name in unknown_names)
    return merged


__all__ = [
    "DockerImageRecord",
    "GithubReleaseRecord",
    "InstallableBase",
    "InstallableRecord",
    "InstallableRecordAdapter",
    "merge_records",
    "parse_installable_record",
]
